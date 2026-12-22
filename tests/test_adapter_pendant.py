"""Isolated MQTT pendant transport fixtures; no broker, LAN or real authority."""

from copy import deepcopy
from dataclasses import asdict, replace
from itertools import count
import json
import os
from pathlib import Path
import socket
import stat
import struct
import tempfile
import time
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from service.adapters import pendant
from service.adapters.base import (
    AdapterConfig, AdapterError, ColourFrame, DispatchContext, DispatchResult,
    PlaySettings, Sample, revision,
)
from service.adapters.memory import ManualClock
from service.adapters.pendant import (
    ForeignSummary, PendantAdapter, PendantBinding, PendantRecoveryFile, Z2MRecoveryProfile,
    build_runtime_adapter,
)
from service.lights import DeviceRef, LightConfig
from test_adapter_interface import AdapterConformance


class Store:
    def __init__(self):
        self.value = {}
        self.fail = False
        self.hook = lambda: None

    def load(self):
        return deepcopy(self.value)

    def save(self, value, *, deadline, is_current):
        self.hook()
        if self.fail or not is_current():
            return False
        self.value = deepcopy(value)
        return True


class Sock:
    def __init__(self):
        self.closed = False
        self.options = []

    def setsockopt(self, *args):
        if self.closed:
            raise OSError(9, "closed fixture socket")
        self.options.append(args)

    def fileno(self):
        return -1 if self.closed else 91

    def close(self):
        self.closed = True


class Receipt:
    def __init__(self, rc=0, published=None, hook=lambda: None, *, auto_handoff=None):
        # Default success is queued. Explicit published=True scripts a network
        # writer winning the race before the adapter's first receipt poll.
        self.rc, self.published, self.hook = rc, False if published is None else published, hook
        self.auto_handoff = published is None if auto_handoff is None else auto_handoff
        self.polls, self.client = 0, None

    def is_published(self):
        self.hook()
        if self.rc:
            raise RuntimeError("publish failed")
        if (self.auto_handoff and self.polls and self.client is not None
                and self.client.socket() is not None and self.client.socket().fileno() != -1):
            self.published = True
        if self.published and self.client is not None and self in self.client.queued:
            self.client.queued.remove(self)
        self.polls += 1
        return self.published


class Client:
    def __init__(self, module, **kwargs):
        self.module, self.construction = module, kwargs
        self.calls, self.subscriptions = [], []
        self.queued = []
        self._socket = Sock()
        self.connected = False
        self.connecting = False
        self.stopped = False
        self.mid = 0
        self.script = []
        self.ack_health = True
        self.on_publish_hook = lambda: None

    def disable_logger(self):
        self.logging_disabled = True

    def max_queued_messages_set(self, count):
        self.queue = count

    def username_pw_set(self, username, password):
        # Do not keep credential material even in fake diagnostic structures.
        self.credentials_present = bool(username and password)

    def reconnect_delay_set(self, **kwargs):
        self.reconnect = kwargs

    def connect_async(self, host, **kwargs):
        self.connection = (host, kwargs)

    def loop_start(self):
        self.connect()

    def connect(self, *, connack=0, suback=None):
        for receipt in self.queued:
            receipt.rc, receipt.published = 7, True  # reconnect drops QoS-0
        self.queued.clear()
        if self._socket is None or self._socket.fileno() == -1:
            self._socket = Sock()
        self.connected = connack == 0
        self.connecting = True
        self.on_socket_open(self, None, self._socket)
        self.on_connect(self, None, None, connack, SimpleNamespace())
        self.connecting = False
        if self.subscriptions:
            self.on_subscribe(self, None, self.mid, suback if suback is not None else [0] * 6, None)

    def subscribe(self, subscriptions):
        self.subscriptions = subscriptions
        self.mid += 1
        if self.ack_health and not self.connecting:
            self.on_subscribe(self, None, self.mid, [0] * 6, None)
        return 0, self.mid

    def is_connected(self):
        return self.connected

    def publish(self, topic, payload, **kwargs):
        # The durable pre-send marker must exist before entering this method.
        if topic.endswith("/set"):
            assert self.module.store.value.get("pending")
        self.calls.append((topic, json.loads(payload), kwargs))
        self.on_publish_hook()
        receipt = self.script.pop(0) if self.script else Receipt(
            rc=4 if self._socket is None else 0, published=False, auto_handoff=True)
        if isinstance(receipt, BaseException):
            raise receipt
        receipt.client = self
        if receipt.rc == 0:
            self.queued.append(receipt)
        return receipt

    def disconnect(self):
        self.connected = False
        self.disconnect_called = True

    def lose(self):
        self.connected = False
        if self._socket is not None:
            self._socket.close()  # Paho can retain this closed object after errors
        self.on_disconnect(self, None, None, 128, None)

    def socket(self):
        return self._socket

    def loop_stop(self):
        self.stopped = True
        if self._socket is not None:
            self._socket.close()

    def message(self, topic, value, *, retain=False):
        payload = value if isinstance(value, bytes) else json.dumps(value).encode()
        self.on_message(self, None, SimpleNamespace(topic=topic, payload=payload, retain=retain))


class MQTT:
    MQTTv5 = 5
    CallbackAPIVersion = SimpleNamespace(VERSION2=2)

    def __init__(self, store):
        self.clients, self.store = [], store

    def Client(self, **kwargs):
        client = Client(self, **kwargs)
        self.clients.append(client)
        return client

    @staticmethod
    def SubscribeOptions(**kwargs):
        return SimpleNamespace(**kwargs)


def profile(**kwargs):
    values = dict(version="z2m-direct-v1", broker_queue=1, admission_queue=2, attempts=2,
                  attempt_timeout=3, retry_backoff=1, deferred=0, device_allowance=5,
                  get_device_reads=True, colour_preserves_power=True, report_delay=1,
                  hue_tolerance=.1, saturation_tolerance=.001, brightness_tolerance=1, mired_tolerance=1)
    return Z2MRecoveryProfile(**dict(values, **kwargs))


class Fixture:
    def __init__(self, test, clock=None, listed_only=False, *, recovery_profile=True, store=None):
        self.clock = clock or ManualClock()
        directory = tempfile.TemporaryDirectory()
        test.addCleanup(directory.cleanup)
        self.directory = Path(directory.name).resolve()
        self.directory.chmod(0o700)
        self.authority = self.directory / "authority"
        self.authority.write_text("MQTT_USER=synthetic-fixture-user\nMQTT_PASS=synthetic-fixture-secret\n")
        self.authority.chmod(0o600)
        self.store = store or Store()
        self.mqtt = MQTT(self.store)
        self.foreign = 0
        self.binding = PendantBinding((DeviceRef("ieee", "0x0200000000000001"),
                                       DeviceRef("mac", "02:00:00:00:00:02")),
                                      ("z2m/example/pendant-up", "z2m/example/pendant-down"), self.authority)
        self.adapter = PendantAdapter(AdapterConfig("pendant", "pendant", listed_only=listed_only),
            self.binding, clock=self.clock, mqtt_module=self.mqtt, recovery_store=self.store,
            recovery_profile=profile() if recovery_profile else None, on_foreign=self.on_foreign)
        test.addCleanup(self.adapter.close)

    def on_foreign(self):
        self.foreign += 1

    def call(self, method, *args, **kwargs):
        return getattr(self.adapter, method)(*args,
            context=DispatchContext.from_receipt(self.clock(), lambda: True), **kwargs)

    @property
    def client(self):
        return self.mqtt.clients[-1]

    def ready(self):
        result = self.call("refresh", "health")
        assert result.error is None, result
        return self

    def uncertain(self):
        receipt = Receipt(published=False)
        def expire_once():
            receipt.hook = lambda: None
            self.clock.advance(3)
        receipt.hook = expire_once
        self.client.script = [receipt]
        result = self.call("set_power", False)
        assert result.outcome == "uncertain", result
        return result

    def drain(self):
        self.clock.advance(33)
        return self.call("tick")

    def observation(self, lamp, *, on=True, hue=30, brightness=200, retain=False):
        self.client.message(self.binding.topics[("up", "down").index(lamp)],
            dict(state="ON" if on else "OFF", brightness=brightness, color_mode="hs",
                 color=dict(hue=hue, saturation=100)), retain=retain)

    def recover(self):
        epoch = self.adapter.snapshot().quarantine.epoch
        self.drain()
        self.clock.advance(self.adapter._window())
        self.call("tick")
        self.call("reconcile", epoch=epoch)
        self.observation("up")
        self.observation("down")
        return self.call("reconcile", epoch=epoch)


class PendantConformance(AdapterConformance, unittest.TestCase):
    def make_adapter(self, clock, listed_only):
        return Fixture(self, clock, listed_only).adapter


class PendantTests(unittest.TestCase):
    def setUp(self):
        self.f = Fixture(self).ready()

    def test_inert_import_and_construction_no_credentials_or_threads(self):
        with patch("service.adapters.pendant._private_read", side_effect=AssertionError()):
            f = Fixture(self)
            self.assertEqual(f.mqtt.clients, [])
            self.assertFalse(f.adapter.pairing_status())
            f.adapter.snapshot()
            f.adapter.truth()
            self.assertEqual(f.mqtt.clients, [])

    def test_mqtt_v5_qos_nolocal_exact_destinations_and_custody(self):
        f, client = self.f, self.f.client
        self.assertEqual(client.construction, dict(callback_api_version=2, protocol=5, reconnect_on_failure=True))
        self.assertEqual(client.queue, 2)
        self.assertEqual(client.reconnect, dict(min_delay=1, max_delay=2))
        self.assertTrue(client.logging_disabled and client.suppress_exceptions and client.credentials_present)
        self.assertEqual(client.connection, ("127.0.0.1", dict(port=1883, keepalive=30, clean_start=True)))
        expected = [base + suffix for base in f.binding.topics for suffix in ("/set/#", "/availability")]
        expected += list(f.binding.topics)
        self.assertEqual([t for t, _ in client.subscriptions], expected)
        self.assertTrue(all(o.qos == 0 and o.noLocal for _, o in client.subscriptions))
        f.call("set_power", True, colour=dict(ct=370))
        self.assertEqual([t for t, _, _ in client.calls], [b + "/set" for b in f.binding.topics])
        self.assertTrue(all(kw == dict(qos=0, retain=False) for _, _, kw in client.calls))
        self.assertIn((socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)), client.socket().options)

    def test_authority_requires_connect_and_complete_suback_reconnect_revalidates(self):
        f = self.f
        f.client.connect(suback=[0, 0, 0, 0, 0, 128])
        self.assertFalse(f.adapter.pairing_status())
        self.assertEqual(f.call("pairing_start").error, "not-paired")
        f.client.connect()
        self.assertTrue(f.adapter.pairing_status())
        f.client.lose()
        self.assertTrue(f.adapter.pairing_status())
        self.assertEqual(f.call("set_power", False).error, "mqtt-disconnected")
        f.client.connect()
        self.assertEqual(f.adapter.truth().state, "ready")
        f.client.connect(connack=0x87)
        self.assertFalse(f.adapter.pairing_status())

    def test_stop_during_quarantine_returns_not_sent_ambiguous_cancelled_without_write(self):
        f = self.f
        result = f.uncertain()
        before = len(f.client.calls)
        stopped = f.call("set_power", False, stop=True)
        self.assertEqual((stopped.outcome, stopped.error, stopped.cancelled),
                         ("not-sent", "ambiguous-command", True))
        self.assertEqual(stopped.quarantine_epoch, result.quarantine_epoch)
        self.assertEqual(len(f.client.calls), before)

    def test_pairing_and_refresh_never_clear_quarantine(self):
        f = self.f
        f.uncertain()
        epoch = f.adapter.snapshot().quarantine.epoch
        self.assertEqual(f.call("pairing_start").error, "device-unreachable")
        for surface in ("health", "layout", "effect-list", "current"):
            f.call("refresh", surface)
        self.assertEqual(f.adapter.snapshot().quarantine.epoch, epoch)
        self.assertIsNone(f.adapter.pendant_snapshot()["sent"])

    def test_disconnect_mid_publish_uncertain_retires_client_never_replays(self):
        f, old = self.f, self.f.client
        old.script = [Receipt(published=False, hook=old.lose)]
        result = f.call("set_power", False)
        self.assertEqual((result.outcome, result.components), ("uncertain", ("uncertain", "not-sent")))
        self.assertTrue(old.socket().closed)
        f.drain()
        self.assertTrue(old.stopped)
        f.call("tick")
        self.assertIsNot(old, f.client)
        self.assertEqual(f.client.calls, [])
        self.assertEqual(len(old.calls), 1)
        old.connect()  # stale callbacks cannot re-authorize/reuse the retired client
        self.assertFalse(old.connected)
        self.assertIsNotNone(f.adapter.snapshot().quarantine)

    def test_late_receipt_reclassifies_without_clearing_or_publishing(self):
        f = self.f
        receipt = Receipt(published=False, hook=lambda: f.clock.advance(3))
        f.client.script = [receipt]
        f.call("set_power", False)
        receipt.hook, receipt.published = lambda: None, True
        f.call("tick")
        record = f.adapter.snapshot().dispatches[-1]
        self.assertEqual((record.outcome, record.draining, record.late_reply), ("accepted", False, True))
        self.assertIsNotNone(f.adapter.snapshot().quarantine)
        self.assertIsNone(f.adapter.pendant_snapshot()["sent"])

    def test_relaxation_requires_drain_window_full_fresh_device_reports_and_matching_epoch(self):
        f = self.f
        f.uncertain()
        epoch = f.adapter.snapshot().quarantine.epoch
        self.assertEqual(f.call("reconcile", epoch=epoch).error, "ambiguous-command")
        f.drain()
        self.assertEqual(f.call("reconcile", epoch=epoch).error, "ambiguous-command")
        f.clock.advance(f.adapter._window())
        f.call("tick")
        self.assertEqual(f.call("reconcile", epoch=epoch - 1).error, "deadline-exceeded")
        self.assertIsNone(f.call("reconcile", epoch=epoch).error)
        f.observation("up", retain=True)
        f.observation("down")
        self.assertEqual(f.call("reconcile", epoch=epoch).error, "device-unreachable")
        f.observation("up")
        self.assertIsNone(f.call("reconcile", epoch=epoch).error)
        snapshot = f.adapter.snapshot()
        self.assertIsNone(snapshot.quarantine)
        self.assertTrue(snapshot.reconciliation.cleared_by_relaxation)
        self.assertFalse(snapshot.reconciliation.ordered)
        self.assertEqual(set(snapshot.reconciliation.state), {"up", "down"})
        self.assertIsNone(f.adapter.pendant_snapshot()["sent"])
        self.assertFalse(f.store.value["pending"])

    def test_missing_profile_and_optimistic_or_incomplete_reports_cannot_clear(self):
        f = Fixture(self, recovery_profile=False).ready()
        f.uncertain()
        f.drain()
        f.clock.advance(10000)
        self.assertEqual(f.call("reconcile", epoch=f.adapter.snapshot().quarantine.epoch).error, "ambiguous-command")
        with self.assertRaises(AdapterError):
            profile(optimistic=True)
        with self.assertRaises(AdapterError):
            profile(get_device_reads=False)
        with self.assertRaises(ValueError):
            PendantAdapter._report(b'{"state":"ON","brightness":200}')

    def test_foreign_set_retained_filter_and_availability_cancel_without_look(self):
        f = self.f
        f.client.message(f.binding.topics[0] + "/set", dict(state="OFF"), retain=True)
        f.client.message("z2m/example/unbound/set", dict(state="OFF"))
        self.assertEqual(f.foreign, 0)
        f.client.message(f.binding.topics[0] + "/set/color", b"opaque")
        self.assertEqual(f.foreign, 1)
        f.client.message(f.binding.topics[1] + "/availability", dict(state="offline"), retain=True)
        self.assertEqual(f.foreign, 1)
        self.assertEqual(f.adapter.truth().state, "offline")
        self.assertEqual(f.adapter.pendant_snapshot()["lamps"]["down"], "offline")
        self.assertEqual(f.client.calls, [])

    def test_partial_pair_fenced_after_upper_never_publishes_complete_sent(self):
        f = self.f
        f.client.script = [Receipt(published=True)]  # write completed before foreign callback
        f.client.on_publish_hook = lambda: f.client.message(f.binding.topics[0] + "/set", dict(state="OFF"))
        result = f.call("apply_colours", ColourFrame(0, PlaySettings(),
            (Sample("up", dict(ct=370)), Sample("down", dict(ct=370)))))
        self.assertEqual((result.outcome, result.components, result.cancelled),
                         ("known-partial", ("accepted", "not-sent"), True))
        self.assertIsNone(result.frame)
        self.assertIsNone(f.adapter.pendant_snapshot()["sent"])
        self.assertEqual(len(f.client.calls), 1)

    def test_nothing_reasserts_person_power_or_brightness_and_no_effect_fallback(self):
        f = self.f
        frame = ColourFrame(0, PlaySettings(), (Sample("up", dict(ct=370)), Sample("down", dict(ct=370))))
        self.assertIsNone(f.call("apply_colours", frame).error)
        f.clock.advance(1)
        self.assertIsNone(f.call("apply_colours", frame).error)
        self.assertTrue(all("state" not in p and "brightness" not in p for _, p, _ in f.client.calls[2:]))
        f.observation("up", on=False)
        self.assertEqual(f.foreign, 1)
        self.assertEqual(f.client.calls[-1][1]["color_temp"], 370)
        before = f.adapter.config
        self.assertEqual(f.adapter.configure_connection(mode="home-assistant", fallback=False).error, "ha-unbound")
        self.assertEqual(f.adapter.config, before)

    def test_apply_step_reuses_exact_producer_horizons_and_pendant_sent(self):
        from service.farbspiel import step_payloads
        f = self.f
        settings = PlaySettings(program="rainbow", brightness=37, round=24, offset=180)
        result = f.call("apply_step", settings, 0)
        self.assertIsNone(result.error)
        expected = step_payloads(vars(settings), 0)
        self.assertEqual([p for _, p, _ in f.client.calls], [expected[p] for p in ("up", "down")])
        sent = f.adapter.pendant_snapshot()["sent"]
        self.assertEqual(set(sent), {"up", "down", "program", "round", "brightness", "offset", "transition", "plays", "direction"})
        self.assertEqual(sent["up"], dict(hue=15, sat=100))
        self.assertEqual(result.frame["sent"]["confirmation"], "handoff")

    def test_prevalidation_and_credential_errors_are_fixed_and_no_secret_repr(self):
        f = Fixture(self)
        f.authority.chmod(0o644)
        result = f.call("refresh", "health")
        self.assertEqual((result.outcome, result.error), ("not-sent", "not-paired"))
        self.assertEqual(f.mqtt.clients, [])
        for value in (repr(f.adapter), repr(f.binding), repr(f.adapter.snapshot()), repr(result)):
            self.assertNotIn("synthetic-fixture", value)
            self.assertNotIn(str(f.authority), value)
        f.authority.chmod(0o600)
        f.call("refresh", "health")
        for colour in ({"hue": 360, "sat": 100}, {"ct": True}):
            self.assertEqual(f.call("set_power", True, colour=colour).error, "bad-request")
        self.assertEqual(f.client.calls, [])

    def test_store_failure_before_publish_is_not_sent_and_restart_quarantines_pending(self):
        f = self.f
        f.store.fail = True
        result = f.call("set_power", False)
        self.assertEqual((result.outcome, result.error), ("not-sent", "internal"))
        self.assertEqual(f.client.calls, [])
        f.store.fail = False
        # Explicit unretired pre-send marker models a crash before classification.
        f.adapter._pending["1"] = dict(payloads=[dict(state="OFF", transition=2)] * 2, monitor=True)
        f.store.value = f.adapter._journal()
        new = Fixture(self, store=f.store).ready()
        self.assertIsNotNone(new.adapter.snapshot().quarantine)
        self.assertEqual(new.adapter.pendant_snapshot()["sent"], None)

    def test_recovery_file_custody_atomic_writes_owner_mode_and_symlinks(self):
        f = self.f
        path = f.directory / "recovery"
        path.write_text("{}")
        path.chmod(0o600)
        store = PendantRecoveryFile(path)
        self.assertTrue(store.save(dict(example=True), deadline=time.monotonic() + 3, is_current=lambda: True))
        self.assertEqual(store.load(), dict(example=True))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            store.load()
        path.chmod(0o600)
        link = f.directory / "link"
        link.symlink_to(path)
        with self.assertRaises(ValueError):
            PendantRecoveryFile(link).load()
        with patch("service.adapters.pendant.os.geteuid", return_value=os.geteuid() + 1):
            with self.assertRaises(ValueError):
                store.load()

    def test_recovery_file_job_replaces_journal_only_without_expiry_or_cancellation(self):
        for expiry in ("none", "adapter", "storage", "cancel"):
            with self.subTest(expiry=expiry):
                f = Fixture(self, clock=ManualClock(wall=1800000000, mono=37))
                path = f.directory / "recovery"
                path.write_text("{}")
                path.chmod(0o600)
                previous_inode = path.stat().st_ino
                f.adapter._store = store = PendantRecoveryFile(path)
                os_clock = ManualClock(mono=50000)
                # Advance pendant-local reads without freezing shared timeouts.
                storage_ticks = count(0, .001)
                storage_time = SimpleNamespace(time=lambda: os_clock().wall,
                    monotonic=lambda: os_clock().mono + next(storage_ticks))
                current = True
                fsync = os.fsync
                def expire(fd):
                    nonlocal current
                    fsync(fd)
                    if expiry == "adapter":
                        f.clock.advance(3)
                    elif expiry == "storage":
                        os_clock.advance(3)
                    elif expiry == "cancel":
                        current = False
                context = DispatchContext(f.clock().mono + 3, lambda: current)
                expected = f.adapter._journal()
                with patch.object(pendant, "time", storage_time), \
                        patch("service.adapters.pendant.os.fsync", expire):
                    saved = f.adapter._save(context)
                    self.assertTrue(f.adapter._store_job["done"].wait(1))
                if expiry == "none":
                    self.assertTrue(saved)
                    self.assertEqual(store.load(), expected)
                    self.assertNotEqual(path.stat().st_ino, previous_inode)
                else:
                    self.assertFalse(saved)
                    self.assertEqual(store.load(), {})
                    self.assertEqual(path.stat().st_ino, previous_inode)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_builder_matches_runtime_row_shape_is_inert_and_strict(self):
        f = self.f
        public = LightConfig(f.adapter.config, "Pendant", "pendant", f.binding.devices, ("output:0", "output:1"))
        row = SimpleNamespace(public=public, endpoint=SimpleNamespace(address="127.0.0.1", port=1883),
            credential=SimpleNamespace(path=f.authority), options=dict(pendant_topics=list(f.binding.topics),
                pendant_recovery_file=str(f.directory / "recovery"), pendant_recovery_profile=vars(profile())))
        with patch("service.adapters.pendant._private_read", side_effect=AssertionError()):
            for kwargs in ({}, dict(clock=f.clock), dict(on_foreign=f.on_foreign),
                           dict(clock=42, on_foreign=f.on_foreign)):
                with self.assertRaises(AdapterError):
                    build_runtime_adapter(row, **kwargs)
            adapter = build_runtime_adapter(row, clock=f.clock, on_foreign=f.on_foreign)
            self.assertFalse(adapter.pairing_status())
            self.assertIsNone(adapter._client)
        self.assertEqual(adapter.config, public.adapter)
        self.assertIs(adapter.clock, f.clock)
        adapter._foreign()
        self.assertEqual(f.foreign, 1)
        row.options["pendant_topics"] = ["z2m/example/+", "z2m/example/other"]
        with self.assertRaises(AdapterError):
            build_runtime_adapter(row, clock=f.clock, on_foreign=f.on_foreign)

    def test_short_suback_never_grants_authority(self):
        f = self.f
        for reasons in ([], [0], [0] * 5):
            f.client.connect(suback=reasons)
            self.assertFalse(f.adapter.pairing_status())
            self.assertFalse(f.adapter._ready)
            self.assertEqual(f.call("pairing_start").error, "not-paired")
            self.assertEqual(f.call("set_power", False).outcome, "not-sent")
        self.assertEqual(f.client.calls, [])
        f.client.connect()
        self.assertEqual(f.adapter.truth().state, "ready")

    def test_disconnect_and_offline_pause_without_foreign_end_then_repaint(self):
        f = self.f
        frame = ColourFrame(0, PlaySettings(), (Sample("up", dict(ct=370)), Sample("down", dict(ct=370))))
        self.assertIsNone(f.call("apply_colours", frame).error)
        f.client.lose()
        self.assertEqual(f.foreign, 0)
        self.assertEqual(f.adapter.pendant_snapshot()["mqtt"], "disconnected")
        self.assertIsNotNone(f.adapter._client)
        self.assertEqual(f.call("apply_colours", frame).error, "mqtt-disconnected")
        f.client.connect()
        f.clock.advance(1)
        self.assertIsNone(f.call("apply_colours", frame).error)
        self.assertTrue(all(p["state"] == "ON" and p["brightness"] == 203 for _, p, _ in f.client.calls[-2:]))
        f.client.message(f.binding.topics[0] + "/availability", b"offline")
        self.assertEqual(f.foreign, 0)
        f.clock.advance(6)
        self.assertIsNone(f.call("refresh", "health").error)  # successful fresh SUBACK
        self.assertIsNone(f.adapter.observe().direct_health)
        self.assertEqual(f.adapter.truth().state, "offline")
        self.assertEqual(f.call("apply_colours", frame).outcome, "not-sent")
        f.client.message(f.binding.topics[0] + "/availability", b"online")
        f.clock.advance(5)
        self.assertIsNone(f.call("refresh", "health").error)
        self.assertIsNone(f.call("apply_colours", frame).error)
        self.assertTrue(all(p["state"] == "ON" for _, p, _ in f.client.calls[-2:]))
        self.assertEqual(f.foreign, 0)

    def request_states(self, at):
        """What a request with this earlier time is judged by, now."""
        truths = self.f.adapter.truth(at=at), self.f.adapter.owner_intent_truth(at=at)
        return {(t.state, t.reachable, t.connection["blocked"]) for t in truths}

    def test_health_renewed_after_the_request_time_still_counts_for_that_request(self):
        # OPS-1086: a Start captures its time, then the 10 s renewal's SUBACK
        # lands before the Start is checked.
        f = self.f
        for _ in range(5):  # beyond one 30 s window in total
            f.clock.advance(10)
            at = f.clock()
            f.client.ack_health = False
            f.adapter._subscribe(f.client)
            f.clock.advance(.04)  # the broker has not answered yet
            self.assertEqual(self.request_states(at), {("ready", True, None)})
            f.client.on_subscribe(f.client, None, f.client.mid, [0] * 6, None)
            f.client.ack_health = True
            self.assertGreater(f.adapter.observe().direct_health, at.mono)
            self.assertEqual(self.request_states(at), {("ready", True, None)})
        # The replaced reading keeps its own 30 s: its age counts, not the renewal's.
        f.clock.advance(30)
        self.assertEqual(f.adapter.truth().state, "ready")
        at = f.clock()
        f.clock.advance(.001)
        expired = f.clock()
        self.assertEqual(f.adapter.truth().state, "offline")
        f.clock.advance(.01)
        self.assertIsNone(f.call("refresh", "health").error)
        self.assertEqual(self.request_states(at), {("ready", True, None)})
        self.assertEqual(self.request_states(expired), {("offline", False, "device-unreachable")})

    def test_health_lost_or_restored_since_the_request_time_still_refuses_it(self):
        f = self.f
        topic = f.binding.topics[0] + "/availability"
        def renew():
            f.adapter._subscribe(f.client)
        def disconnected():
            f.adapter._on_disconnect(f.client, None)
        def reconnected():
            f.adapter._on_disconnect(f.client, None)
            f.client.connect()
        def reconnected_and_renewed():
            reconnected()
            f.clock.advance(.01)
            renew()
        def lamp_offline():
            f.client.message(topic, b"offline")
            self.assertIsNone(f.call("refresh", "health").error)
        def lamp_returned():
            f.client.message(topic, b"offline")
            f.client.message(topic, b"online")
            renew()
        def renewed_then_lost():
            renew()
            f.client.message(topic, b"offline")
        def subscription_refused():
            f.client.connect(suback=[128] * 6)
        for event in (disconnected, reconnected, reconnected_and_renewed, lamp_offline, lamp_returned,
                      renewed_then_lost, subscription_refused):
            with self.subTest(event=event.__name__):
                f.clock.advance(6)
                f.client.message(topic, b"online")
                f.client.connect()
                f.clock.advance(6)
                self.assertIsNone(f.call("refresh", "health").error)
                f.clock.advance(6)
                at = f.clock()
                self.assertEqual(self.request_states(at), {("ready", True, None)})
                f.clock.advance(.02)
                event()
                f.clock.advance(.02)
                self.assertEqual({state for state, _, _ in self.request_states(at)},
                                 {"unpaired" if event is subscription_refused else "offline"})

    def test_reading_taken_during_a_lamp_outage_never_counts_as_the_replaced_one(self):
        f = self.f
        topic = f.binding.topics[0] + "/availability"
        f.clock.advance(10)
        f.client.message(topic, b"offline")
        f.adapter._subscribe(f.client)  # a late SUBACK, its refresh has given up
        f.clock.advance(1)
        at = f.clock()  # the lamp is still offline when this Start arrives
        f.clock.advance(.02)
        f.adapter._subscribe(f.client)  # and the broker answers once more
        self.assertEqual(self.request_states(at), {("offline", False, "device-unreachable")})
        f.client.message(topic, b"online")
        f.adapter._subscribe(f.client)
        self.assertEqual(f.adapter.truth().state, "ready")
        self.assertEqual(self.request_states(at), {("offline", False, "device-unreachable")})

    # Every way the adapter can learn that the lamps changed other than through
    # its own running programme, with health intact: (name, event).
    SIGNS = (
        ("OFF", lambda f: f.client.message(f.binding.topics[1] + "/set", dict(state="OFF"))),
        ("TOGGLE", lambda f: f.client.message(f.binding.topics[1] + "/set", dict(state="TOGGLE"))),
        ("ON", lambda f: f.client.message(f.binding.topics[1] + "/set", dict(state="ON"))),
        ("brightness", lambda f: f.client.message(f.binding.topics[1] + "/set", dict(brightness=30))),
        ("colour", lambda f: f.client.message(f.binding.topics[1] + "/set/color_temp", b"370")),
        ("unreadable command", lambda f: f.client.message(f.binding.topics[1] + "/set", b"\xff")),
        ("report OFF", lambda f: f.observation("up", on=False)),
        ("report OFF taken for our own", lambda f: f.observation("up", on=False)),
        ("unreadable report", lambda f: f.client.message(f.binding.topics[0], b"\xff")),
        ("oversized report", lambda f: f.client.message(f.binding.topics[0], b" " * 4097)),
        ("own look", lambda f: f.call("set_power", True, colour=dict(ct=427))),
        ("Stop", lambda f: f.call("set_power", False, stop=True)),
        ("lamp lost and back", lambda f: [f.client.message(f.binding.topics[0] + "/availability", state)
                                          for state in (b"offline", b"online")]),
    )

    def test_any_foreign_sign_since_the_replaced_reading_keeps_an_older_request_refused(self):
        # OPS-1086: a refused Start is harmless, lamps that come back on after
        # somebody turned them off are not.
        def renew(f):
            f.adapter._subscribe(f.client)
            self.assertEqual(f.adapter.truth().state, "ready")
        settings = PlaySettings(program="rainbow", brightness=37, round=24)
        for reviewed in (False, True):
            for running in (False, True):
                for name, sign in (("nothing", lambda f: None),
                                   ("nothing but the controller's own end", lambda f: f.adapter.cancel()), *self.SIGNS,
                                   *(() if running else [("report ON", lambda f: f.observation("up"))])):
                    for moment in ("before the request", "before the renewal", "after the renewal"):
                        with self.subTest(reviewed=reviewed, running=running, sign=name, moment=moment):
                            f = self.f = Fixture(self, recovery_profile=reviewed).ready()
                            f.clock.advance(6)
                            if name == "report OFF taken for our own":
                                self.assertIsNone(f.call("set_power", False).error)
                            if running:
                                self.assertIsNone(f.call("apply_step", settings, 0, start=True).error)
                            renew(f)
                            f.clock.advance(1.5)
                            if running:  # the programme's own frame and its reports
                                self.assertIsNone(f.call("apply_step", settings, .1).error)
                                f.observation("up")
                                f.observation("down")
                            if moment == "before the request":
                                sign(f)
                            f.clock.advance(.02)
                            at = f.clock()
                            f.clock.advance(.02)
                            if moment == "before the renewal":
                                sign(f)
                            f.clock.advance(.02)
                            renew(f)
                            f.clock.advance(.02)
                            if moment == "after the renewal":
                                sign(f)
                                if name == "lamp lost and back":
                                    renew(f)
                            self.assertEqual(self.request_states(at), {("ready", True, None)} if name.startswith("nothing")
                                             else {("offline", False, "device-unreachable")})
                            if name.endswith("our own"):
                                self.assertEqual(f.foreign, 0)  # refused although nobody was recognised

    def test_diverging_report_of_a_reviewed_run_keeps_an_older_request_refused(self):
        frame = ColourFrame(0, PlaySettings(), (Sample("up", dict(ct=370)), Sample("down", dict(ct=370))))
        for diverging in (False, True):
            with self.subTest(diverging=diverging):
                f = self.f = Fixture(self).ready()
                self.assertIsNone(f.call("apply_colours", frame, start=True).error)
                f.adapter._subscribe(f.client)
                f.clock.advance(10)  # the frame has settled: reports must match it
                at = f.clock()
                f.clock.advance(.02)
                f.client.message(f.binding.topics[0], dict(state="ON", brightness=20 if diverging else
                    f.client.calls[-2][1]["brightness"], color_mode="color_temp", color_temp=370))
                self.assertEqual(f.foreign, int(diverging))
                f.adapter._subscribe(f.client)
                self.assertEqual(self.request_states(at), {("offline", False, "device-unreachable")} if diverging
                                 else {("ready", True, None)})

    def test_replayed_retained_messages_of_a_renewal_are_no_foreign_sign(self):
        # The broker repeats these after every SUBSCRIBE, so after every renewal.
        f = self.f
        def replay():
            for topic in f.binding.topics:
                f.client.message(topic + "/availability", dict(state="online"), retain=True)
                f.client.message(topic + "/set", dict(state="OFF"), retain=True)
            f.observation("up", on=False, retain=True)
        replay()
        f.clock.advance(10)
        f.adapter._subscribe(f.client)
        replay()
        f.clock.advance(10)
        at = f.clock()
        f.clock.advance(.02)
        f.adapter._subscribe(f.client)
        replay()
        self.assertEqual(self.request_states(at), {("ready", True, None)})

    def test_newer_look_or_outside_off_keeps_the_strict_refusal_of_an_older_request(self):
        for name in ("own look", "outside OFF"):
            with self.subTest(newer=name):
                f = self.f = Fixture(self, recovery_profile=False).ready()
                f.clock.advance(10)
                at = f.clock()
                f.clock.advance(.02)
                if name == "own look":
                    self.assertIsNone(f.call("set_power", False).error)
                else:
                    f.client.message(f.binding.topics[1] + "/set", dict(state="OFF"))
                f.clock.advance(.02)
                self.assertIsNone(f.call("refresh", "health").error)
                self.assertEqual(self.request_states(at), {("offline", False, "device-unreachable")})
                f.clock.advance(.02)
                self.assertEqual(self.request_states(f.clock()), {("ready", True, None)})

    def test_delayed_own_off_after_start_is_correlated_until_original_transition_settles(self):
        f = self.f
        self.assertIsNone(f.call("set_power", False).error)
        f.clock.advance(1.2)
        frame = ColourFrame(0, PlaySettings(), (Sample("up", dict(ct=370)), Sample("down", dict(ct=370))))
        self.assertIsNone(f.call("apply_colours", frame).error)
        f.clock.advance(1.2)  # after T=2, still within T + report_delay=3
        self.assertEqual(f.adapter._own_off_until, dict(up=3, down=3))
        f.observation("up", on=False)
        f.observation("down", on=False)
        self.assertEqual(f.foreign, 0)
        self.assertTrue(f.adapter._owned)
        self.assertIsNotNone(f.adapter.pendant_snapshot()["sent"])
        f.clock.advance(.7)
        f.observation("up", on=False)
        self.assertEqual(f.foreign, 1)
        self.assertEqual(len(f.client.calls), 4)

    def test_bare_on_correction_is_exact_v2_per_lamp_payload_with_no_brightness(self):
        f = self.f
        self.assertIsNone(f.call("correct_bare_on", "down").error)
        self.assertEqual(f.client.calls, [(f.binding.topics[1] + "/set",
            dict(color_temp=427, transition=2), dict(qos=0, retain=False))])
        self.assertIsNone(f.adapter.pendant_snapshot()["sent"])
        self.assertEqual(f.call("correct_bare_on", "other").error, "bad-request")
        self.assertEqual(len(f.client.calls), 1)
        f.clock.advance(1)
        self.assertIsNone(f.call("correct_bare_on", "up").error)
        self.assertEqual(f.client.calls[-1][0], f.binding.topics[0] + "/set")

    def test_pair_correction_uses_one_journalled_dispatch_without_an_inter_lamp_floor(self):
        f = self.f
        handoffs = []
        f.client.on_publish_hook = lambda: handoffs.append((f.clock().mono, deepcopy(f.store.value["pending"])))
        result = f.call("correct_bare_on", ("up", "down"))
        self.assertIsNone(result.error)
        self.assertEqual(result.components, ("accepted", "accepted"))
        self.assertEqual(f.client.calls, [(topic + "/set", dict(color_temp=427, transition=2),
            dict(qos=0, retain=False)) for topic in f.binding.topics])
        self.assertEqual([at for at, _ in handoffs], [0, 0])
        self.assertEqual(handoffs[0][1], handoffs[1][1])
        self.assertEqual(next(iter(handoffs[0][1].values()))["payloads"],
                         [dict(color_temp=427, transition=2)] * 2)
        self.assertEqual(f.store.value["pending"], {})
        self.assertIsNone(f.adapter.pendant_snapshot()["sent"])

    def test_pair_correction_rejects_empty_duplicate_or_unknown_lamps(self):
        f = self.f
        for lamps in ((), ("up", "up"), ("up", "other"), ("up", "down", "up"), None):
            with self.subTest(lamps=lamps):
                self.assertEqual(f.call("correct_bare_on", lamps).error, "bad-request")
        self.assertEqual(f.client.calls, [])

    def test_foreign_summary_is_bounded_typed_non_retained_and_preserves_cancellation(self):
        f, summaries = self.f, []
        f.adapter.set_on_foreign_summary(summaries.append)
        topic = f.binding.topics[0] + "/set/state"
        f.client.message(topic, b"ON", retain=True)
        self.assertEqual((summaries, f.foreign), ([], 0))
        f.clock.advance(.25)
        f.client.message(topic, b" on ")
        self.assertEqual(summaries, [ForeignSummary("up", "ON", False, .25)])
        self.assertEqual(asdict(summaries[0]), dict(lamp="up", state="ON", colour=False, arrived=.25,
                                                  detection_sequence=0))
        f.client.message(f.binding.topics[1] + "/set", b"x" * 100000)
        self.assertEqual(summaries[-1], ForeignSummary("down", None, True, .25))
        self.assertEqual(f.foreign, 2)
        self.assertEqual(f.client.calls, [])
        with self.assertRaises(AdapterError):
            f.adapter.set_on_foreign_summary(None)
        f.adapter.set_on_foreign_summary(lambda summary: (_ for _ in ()).throw(RuntimeError()))
        f.client.message(topic, b"OFF")
        self.assertEqual(f.foreign, 3)  # a failed notification cannot suppress cancellation

    def test_foreign_summary_normalization_matches_v2_colour_and_opaque_command_fences(self):
        f, summaries = self.f, []
        f.adapter.set_on_foreign_summary(summaries.append)
        cases = (("", dict(state="on"), "ON", False),
                 ("", b'"off"', "OFF", False),
                 ("/state", b"toggle", "TOGGLE", False),
                 ("", dict(state="ON", color_temp=350), "ON", True),
                 ("/color", b'{"hue":120}', None, True),
                 ("", dict(state="ON", brightness=40), "ON", False),
                 ("", dict(brightness=40), "ON", False),
                 ("/brightness", b"40", "ON", False),
                 ("/brightness", b"0", "OFF", False),
                 ("", dict(state="ON", brightness_percent=50), "ON", False),
                 ("", dict(transition=2), None, False),
                 ("", {}, None, False),
                 ("/unknown", b"ON", "ON", False),
                 ("", b"{invalid", None, True),
                 ("", b'{"state":"ON","state":"OFF"}', "OFF", False))
        for suffix, payload, state, colour in cases:
            with self.subTest(suffix=suffix, payload=payload):
                f.client.message(f.binding.topics[0] + "/set" + suffix, payload)
                self.assertEqual(summaries[-1], ForeignSummary("up", state, colour, f.clock().mono))
        self.assertEqual(f.foreign, len(cases))
        before = len(summaries)
        f.adapter._foreign()  # uncertainty/report divergence carries no command guess
        self.assertEqual((len(summaries), f.foreign), (before, len(cases) + 1))

    def test_foreign_summary_arrival_precedes_normalization_and_gates_remain_inert(self):
        from service import farbspiel
        f, summaries = self.f, []
        f.adapter.set_on_foreign_summary(summaries.append)
        normalize = farbspiel.foreign_summary
        def delayed(*args):
            f.clock.advance(.4)
            return normalize(*args)
        with patch.object(farbspiel, "foreign_summary", side_effect=delayed):
            f.client.message(f.binding.topics[0] + "/set", b"ON")
        self.assertEqual(summaries, [ForeignSummary("up", "ON", False, 0)])
        f.client.lose()
        f.client.message(f.binding.topics[0] + "/set", b"ON")
        self.assertEqual(len(summaries), 1)
        f.client.connect()
        f.adapter._tainted = True
        f.client.message(f.binding.topics[0] + "/set", b"ON")
        self.assertEqual(len(summaries), 1)

    def test_clean_close_disables_linger_and_disconnects_gracefully_abort_keeps_rst(self):
        f, client = self.f, self.f.client
        self.assertIsNone(f.call("set_power", False).error)
        f.adapter.close()
        self.assertEqual(client.socket().options[-1],
                         (socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 0, 0)))
        self.assertTrue(client.disconnect_called and client.stopped)
        self.assertEqual(client.socket().fileno(), -1)
        other = Fixture(self).ready()
        other.uncertain()
        old = other.client
        other.adapter.close()
        self.assertNotIn((socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 0, 0)), old.socket().options)
        self.assertEqual(old.socket().fileno(), -1)

    def test_tainted_client_with_reopened_socket_never_uses_graceful_close(self):
        f = self.f
        f.uncertain()
        old = f.client
        old._socket = Sock()  # a tainted reconnect raced retirement
        f.adapter.close()
        self.assertEqual(old.socket().options[-1],
                         (socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)))
        self.assertNotIn((socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 0, 0)), old.socket().options)
        self.assertEqual(old.socket().fileno(), -1)
        self.assertTrue(old.stopped)

    def test_animation_floor_with_and_without_profile(self):
        frame = ColourFrame(0, PlaySettings(), (Sample("up", dict(ct=370)), Sample("down", dict(ct=370))))
        f = self.f
        self.assertIsNone(f.call("apply_colours", frame).error)
        second = f.adapter.apply_colours(frame, context=DispatchContext(f.clock().mono + .04, lambda: True))
        self.assertEqual((second.outcome, second.error), ("not-sent", "deadline-exceeded"))
        self.assertEqual(len(f.client.calls), 2)
        other = Fixture(self, recovery_profile=False).ready()
        self.assertIsNone(other.call("apply_colours", frame).error)
        second = other.adapter.apply_colours(frame, context=DispatchContext(other.clock().mono + .04, lambda: True))
        self.assertEqual((second.outcome, second.error), ("not-sent", "deadline-exceeded"))
        other.clock.advance(1)
        self.assertIsNone(other.call("apply_colours", frame).error)
        self.assertEqual(len(other.client.calls), 4)
        self.assertEqual([body for _, body, _ in other.client.calls],
                         [dict(state="ON", brightness=203, color_temp=370, transition=.3)] * 4)

    def test_no_profile_foreign_between_lamps_fences_remaining_frame(self):
        f = Fixture(self, recovery_profile=False).ready()
        frame = ColourFrame(0, PlaySettings(), (Sample("up", dict(ct=370)), Sample("down", dict(ct=370))))
        self.assertIsNone(f.call("apply_colours", frame).error)
        f.clock.advance(1)
        def intervene():
            f.client.message(f.binding.topics[0] + "/set", dict(state="OFF"))
        f.client.script = [Receipt(published=True, hook=intervene)]
        result = f.call("apply_colours", frame)
        self.assertEqual((result.outcome, result.error, result.cancelled),
                         ("known-partial", "deadline-exceeded", True))
        self.assertEqual(result.components, ("accepted", "not-sent"))
        self.assertEqual(f.foreign, 1)
        self.assertEqual(len(f.client.calls), 3)
        self.assertIsNone(result.frame)
        self.assertIsNone(f.adapter.pendant_snapshot()["sent"])

    def test_pairing_validation_transport_failure_is_device_unreachable(self):
        f = Fixture(self)
        original = f.mqtt.Client
        def disconnected(**kwargs):
            client = original(**kwargs)
            client.loop_start = lambda: None  # connection cannot complete
            return client
        f.mqtt.Client = disconnected
        result = f.adapter.pairing_start(context=DispatchContext(f.clock().mono + .04, lambda: True))
        self.assertEqual((result.outcome, result.error), ("not-sent", "device-unreachable"))

    def test_fixture_models_paho_queued_success_no_conn_and_reconnect_drop(self):
        f = self.f
        receipt = f.client.publish(f.binding.topics[0] + "/get", "{}", qos=0, retain=False)
        self.assertFalse(receipt.published)
        self.assertEqual(f.client.queued, [receipt])
        self.assertFalse(receipt.is_published())
        self.assertTrue(receipt.is_published())
        pending = Receipt(published=False)
        f.client.script = [pending]
        f.client.publish(f.binding.topics[0] + "/get", "{}", qos=0, retain=False)
        f.client.lose()
        self.assertEqual(f.client.socket().fileno(), -1)
        with self.assertRaises(OSError):
            f.client.socket().setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        f.client.connect()
        self.assertEqual((pending.rc, pending.published, f.client.queued), (7, True, []))
        with self.assertRaises(RuntimeError):
            pending.is_published()
        f.client._socket = None
        failed = f.client.publish(f.binding.topics[0] + "/get", "{}", qos=0, retain=False)
        self.assertEqual((failed.rc, f.client.queued), (4, []))


if __name__ == "__main__":
    unittest.main()
