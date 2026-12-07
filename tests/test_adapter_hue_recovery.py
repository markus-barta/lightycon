"""Hue r4 recovery and ownership regressions; synthetic resources, no LAN.

The committed certificate/private-key pair is PUBLIC TEST MATERIAL, never an
operator credential. These tests run without invoking a certificate tool.
"""

from copy import deepcopy
from dataclasses import replace
import json
import os
from pathlib import Path
import socket
import struct
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from service.adapters.base import AdapterConfig, AdapterError, Moment
from service.adapters.hue import (
    ClipReply, HueAdapter, HueBridge, HueHTTPS, HueRecoveryJournal, _BridgeHTTPSConnection,
)
from fakes.hue_bridge_fake import HueBridgeFake, HueTLSFake, make_hue, resource_id
from test_adapter_hue import frame_for
from fakes.hue_calls import call as _call, last_result
from test_adapter_interface import ErrorAssertions


class DeferredHTTPS(HueHTTPS):
    """Use production request/drain logic with a controlled, non-network peer."""

    def __init__(self, model):
        super().__init__(bridge_id=HueTLSFake.bridge_id, bridge_mac=HueTLSFake.bridge_mac,
                         load_credentials=lambda: dict(application_key="synthetic-test-only", client_key="00" * 16))
        self.model = model
        self.entered, self.finish = threading.Event(), threading.Event()
        self.abort, self.verify_close = False, True
        self.opened = []

    def request(self, method, path, body=None, **kwargs):
        if method != "PUT":
            return self.model.request(method, path, body, **kwargs)
        if not self.finish.is_set():
            kwargs["timeout"] = min(.1, kwargs["timeout"])
        return super().request(method, path, body, **kwargs)

    def _connection(self, timeout):
        owner = self
        class Socket:
            closed = False
            def settimeout(self, value):
                pass
            def close(self):
                self.closed = True
            def fileno(self):
                return -1 if self.closed else 99
        class Response:
            status = 200
            def read(self, limit):
                return json.dumps(connection.reply.body).encode()
            def getheader(self, name):
                return None
            def close(self):
                self.closed = True
        class Connection:
            bytes_started = False
            abortive = owner.verify_close
            sock = opened_socket = Socket()
            response = None
            def connect(self):
                pass
            def request(self, method, path, payload, headers):
                self.bytes_started = True
                self.reply = owner.model.request(method, path, json.loads(payload))
            def getresponse(self):
                owner.entered.set()
                if not owner.finish.wait(3):
                    raise AssertionError("deferred peer watchdog")
                if owner.abort:
                    raise TimeoutError()
                self.response = Response()
                return self.response
            def close(self):
                self.sock.close()
        connection = Connection()
        self.opened.append(connection)
        return connection


class HueRecoveryTests(ErrorAssertions, unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="hue-recovery-test-")
        os.chmod(self.directory.name, 0o700)
        self.journal = HueRecoveryJournal(self.directory.name)
        self.model = HueBridgeFake()
        self.transport = DeferredHTTPS(self.model)
        self.bridge = HueBridge(self.transport, clock=self.model.clock, wait=self.model.clock.advance,
                                recovery=self.journal)
        self.adapter = HueAdapter(AdapterConfig("area", "hue"), bridge=self.bridge, binding=self.model.binding)
        _call(self.adapter, 'refresh', "health")
        _call(self.adapter, 'refresh', "layout")

    def tearDown(self):
        self.transport.finish.set()
        exchange = self.transport._exchange
        if exchange is not None:
            self.assertTrue(exchange.done.wait(2))
        try:
            self.bridge.close()
        except AdapterError as error:
            # The torn-journal case deliberately makes normal retirement fail.
            # Release only this test's inert registry object before disposing
            # its temporary directory; the failure was asserted by the test.
            self.assertEqual(error.word, "persistence-failed")
            with patch.object(self.journal, "save", return_value=None):
                self.bridge.close()
        self.directory.cleanup()

    def uncertain(self):
        self.assertRefused("ambiguous-command", lambda: _call(self.adapter, 'set_power', True, colour={"ct": 370}))
        self.assertTrue(self.transport.entered.wait(2))
        self.assertTrue(self.adapter.observe().ambiguous)
        self.assertEqual(len(self.model.commands), 1)

    def complete(self, *, abort=False):
        self.transport.abort = abort
        if abort:
            self.model.clock.advance(max(self.adapter._drain_until.values()) - self.model.clock().mono)
        self.transport.finish.set()
        self.assertTrue(self.transport._exchange.done.wait(2))
        _call(self.adapter, 'reconcile')  # observes closure and starts S; no clearance

    def relaxed(self):
        self.uncertain()
        self.complete(abort=True)
        self.model.clock.advance(5)
        _call(self.adapter, 'reconcile')
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertEqual(self.adapter.recovery_record["result"], "cleared by relaxation")
        self.transport.abort = False

    def test_drain_keeps_connection_and_capacity_until_resolution(self):
        self.uncertain()
        connection = self.transport.opened[0]
        self.assertFalse(connection.sock.closed)
        self.assertGreaterEqual(connection._read_deadline - time.monotonic(), 32)
        calls = len(self.model.calls)
        self.assertRefused("deadline-exceeded", lambda: self.bridge._read(
            "light", self.model.clock().mono + .001))
        self.assertEqual(len(self.model.calls), calls)
        self.assertRefused("deadline-exceeded", lambda: self.transport.request(
            "PUT", "/clip/v2/resource/light/" + resource_id(200), {"on": {"on": False}}, timeout=.01))
        self.assertEqual(len(self.transport.opened), 1)
        self.complete()
        self.assertTrue(connection.sock.closed)
        self.assertTrue(connection.response.closed)
        self.assertEqual(self.adapter.late_results[-1].outcome, "accepted")
        self.assertTrue(self.adapter.late_results[-1].cancelled)
        self.assertTrue(self.adapter.observe().ambiguous, "late acceptance alone cannot reconcile")
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_abort_five_second_window_and_complete_evidence_are_all_required(self):
        self.uncertain()
        self.complete(abort=True)
        self.model.clock.advance(4)
        _call(self.adapter, 'reconcile')
        self.assertTrue(self.adapter.observe().ambiguous)
        self.model.clock.advance(1)
        brightness = self.model.resources["light"][1].pop("dimming")
        _call(self.adapter, 'reconcile')
        self.assertTrue(self.adapter.observe().ambiguous)
        self.model.resources["light"][1]["dimming"] = brightness
        _call(self.adapter, 'reconcile')
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertEqual(self.adapter.recovery_record["result"], "cleared by relaxation")
        self.assertEqual(len(self.model.commands), 1, "no uncertain replay or recovery look")
        self.assertIsNone(self.adapter.read_frame()["frame"])
        saved = self.journal.load(self.adapter._recovery_key)
        self.assertEqual(saved["diagnostic"]["result"], "cleared by relaxation")

    def test_unverified_close_cannot_enable_relaxation(self):
        self.transport.verify_close = False
        self.uncertain()
        self.complete(abort=True)
        self.model.clock.advance(600)
        _call(self.adapter, 'reconcile')
        self.assertTrue(self.adapter.observe().ambiguous)

    def test_early_eof_cannot_shorten_the_thirty_second_drain_allowance(self):
        self.uncertain()
        self.transport.abort = True
        self.transport.finish.set()
        self.assertTrue(self.transport._exchange.done.wait(2))
        _call(self.adapter, 'reconcile')
        self.model.clock.advance(5)
        _call(self.adapter, 'reconcile')
        self.assertTrue(self.adapter.observe().ambiguous)
        self.model.clock.advance(max(self.adapter._drain_until.values()) - self.model.clock().mono)
        _call(self.adapter, 'reconcile')
        self.assertTrue(self.adapter.observe().ambiguous)
        self.model.clock.advance(5)
        _call(self.adapter, 'reconcile')
        self.assertFalse(self.adapter.observe().ambiguous)

    def test_window_observation_cannot_clear_a_newer_epoch(self):
        self.uncertain()
        self.complete(abort=True)
        self.model.clock.advance(5)
        def race(method, path):
            if path.endswith("/light"):
                self.bridge._cancel(self.adapter, ambiguous=True)
        self.model.after_request = race
        _call(self.adapter, 'reconcile')
        self.assertTrue(self.adapter.observe().ambiguous)
        self.assertIsNone(self.adapter.recovery_record)

    def test_relaxation_retains_guard_and_binding_checks(self):
        self.uncertain()
        self.complete(abort=True)
        self.model.clock.advance(5)
        self.model.external()
        _call(self.adapter, 'reconcile')
        self.assertTrue(self.adapter.observe().ambiguous)
        self.assertEqual(self.adapter.truth().connection["blocked"], "syncing")
        self.model.idle()
        self.adapter._is_binding_current = lambda: False
        _call(self.adapter, 'reconcile')
        self.assertTrue(self.adapter.observe().ambiguous)
        self.adapter._is_binding_current = lambda: True
        _call(self.adapter, 'reconcile')
        self.assertFalse(self.adapter.observe().ambiguous)

    def test_suspected_late_write_restarts_relaxation_durably(self):
        self.relaxed()
        _call(self.adapter, 'set_power', False)
        _call(self.adapter, 'reconcile')  # observe the new intent before a new transition
        # A later old command becomes observable after a new accepted off.
        light = self.model.resources["light"][0]
        light.update(on={"on": True}, dimming={"brightness": round(200 / 254 * 100, 4)},
                     color_temperature={"mirek": 370})
        _call(self.adapter, 'reconcile')
        self.assertTrue(self.adapter.observe().ambiguous)
        self.assertEqual(self.adapter._suspicion_k, 1)
        self.assertEqual(self.adapter.recovery_record["result"], "suspected late-write violation")
        saved = self.journal.load(self.adapter._recovery_key)
        self.assertEqual(saved["backoff"]["k"], 1)
        self.assertEqual(saved["diagnostic"]["result"], "suspected late-write violation")
        self.model.clock.advance(9)
        _call(self.adapter, 'reconcile')
        self.assertTrue(self.adapter.observe().ambiguous)
        self.model.clock.advance(1)
        _call(self.adapter, 'reconcile')
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertEqual(self.adapter._suspicion_k, 1, "unchanged observation is not another incident")
        self.assertEqual(len(self.model.commands), 4, "detector sends no compensating look")

    def test_monitor_requires_qualifying_match_and_expires_at_ten_minutes(self):
        self.relaxed()
        _call(self.adapter, 'set_power', False)
        self.model.resources["light"][0]["on"]["on"] = True
        self.model.resources["light"][0]["color_temperature"]["mirek"] = 400
        _call(self.adapter, 'reconcile')
        self.assertFalse(self.adapter.observe().ambiguous)
        self.model.clock.advance(601)
        self.model.resources["light"][0]["color_temperature"]["mirek"] = 370
        _call(self.adapter, 'reconcile')
        self.assertFalse(self.adapter.observe().ambiguous)

    def test_marker_is_durable_before_the_transport_can_transmit(self):
        checks = []
        lock_checks = []
        def before(method, path):
            if method == "PUT":
                record = self.journal.load(self.adapter._recovery_key)
                checks.append(bool(record["pending"]))
        caller = threading.current_thread()
        request = self.transport.request
        def unlocked_request(method, *args, **kwargs):
            if method == "PUT":
                # Observe caller ownership before the production HTTPS worker
                # checks durability; assert after the adapter returns.
                lock_checks.append((threading.current_thread(), self.bridge._lock._is_owned()))
            return request(method, *args, **kwargs)
        self.model.before_request = before
        self.transport.finish.set()
        with patch.object(self.transport, "request", side_effect=unlocked_request), patch(
                "service.adapters.hue.os.fsync", wraps=os.fsync) as sync:
            _call(self.adapter, 'set_power', False)
        self.assertEqual(checks, [True, True, True])
        self.assertEqual(len(lock_checks), 3)
        self.assertEqual(lock_checks, [(caller, False)] * 3)
        self.assertGreaterEqual(sync.call_count, 12)  # file + directory, marking + retirement
        self.assertEqual(self.journal.load(self.adapter._recovery_key)["pending"], {})

    def test_journal_failure_prevents_transmission(self):
        with patch.object(self.journal, "save", side_effect=OSError()):
            self.assertRefused("internal", lambda: _call(self.adapter, 'set_power', False))
        self.assertEqual(self.model.commands, [])
        self.assertEqual(self.transport.opened, [])

    def test_journal_failure_after_transmission_preserves_ambiguity_and_cancellation(self):
        save = self.journal.save
        def fail_quarantine(key, record):
            if record["quarantined"]:
                raise OSError()
            save(key, record)
        with patch.object(self.journal, "save", side_effect=fail_quarantine):
            self.uncertain()
        self.assertTrue(self.adapter.observe().ambiguous)
        self.assertTrue(last_result(self.adapter).cancelled)
        self.assertEqual(last_result(self.adapter).outcome, "uncertain")
        self.assertTrue(self.journal.load(self.adapter._recovery_key)["pending"])

    def test_slow_durable_mark_cannot_extend_the_original_request_deadline(self):
        save = self.journal.save
        def slow(key, record):
            save(key, record)
            if record["pending"]:
                self.model.clock.advance(3)
        with patch.object(self.journal, "save", side_effect=slow):
            self.assertRefused("deadline-exceeded", lambda: _call(self.adapter, 'set_power', False))
        self.assertEqual(self.model.commands, [])
        self.assertEqual(self.transport.opened, [])

    def test_production_dispatch_requires_a_durable_journal(self):
        self.bridge._recovery = None
        try:
            self.assertRefused("internal", lambda: _call(self.adapter, 'set_power', False))
            self.assertEqual(self.transport.opened, [])
        finally:
            self.bridge._recovery = self.journal

    def test_journal_has_one_lifetime_owner_and_retired_bridges_cannot_overwrite(self):
        second = HueRecoveryJournal(self.directory.name)
        with self.assertRaises(BlockingIOError):
            second.load(self.adapter._recovery_key)
        self.bridge.close()
        record = second.load(self.adapter._recovery_key)
        record["epoch"] += 100
        second.save(self.adapter._recovery_key, record)
        _call(self.adapter, 'refresh', "current")
        self.bridge.close()  # idempotent retirement must not re-save old epochs
        self.assertEqual(second.load(self.adapter._recovery_key)["epoch"], record["epoch"])
        second.close(self.adapter._recovery_key)

    def test_regrouping_outputs_cannot_erase_an_unretired_dispatch(self):
        self.uncertain()
        self.complete(abort=True)
        self.bridge.close()
        binding = replace(self.model.binding, elements=self.model.binding.elements[:2],
                          channels=tuple(pair for pair in self.model.binding.channels if pair[1] != 5))
        replacement = HueBridge(self.transport, clock=self.model.clock, wait=self.model.clock.advance,
                                recovery=HueRecoveryJournal(self.directory.name))
        adapter = HueAdapter(AdapterConfig("area", "hue"), bridge=replacement, binding=binding)
        _call(adapter, 'refresh', "health")
        self.assertTrue(adapter.observe().ambiguous)
        self.assertTrue(adapter._recovery_bad)
        replacement.close()

    def test_journal_lifetime_lock_follows_each_physical_output_across_groupings(self):
        second = HueRecoveryJournal(self.directory.name)
        with self.assertRaises(BlockingIOError):
            second.load("a" * 64, outputs=self.adapter._output_keys[:2])

    def test_restart_preserves_unretired_work_epochs_and_ignores_old_monotonic_time(self):
        self.uncertain()
        self.complete(abort=True)
        old_epoch = self.adapter._quarantine_epoch
        self.bridge.close()
        self.model.clock.mono = 0  # a different process's monotonic origin
        replacement = HueBridge(self.transport, clock=self.model.clock, wait=self.model.clock.advance,
                                recovery=HueRecoveryJournal(self.directory.name))
        adapter = HueAdapter(AdapterConfig("area", "hue"), bridge=replacement, binding=self.model.binding)
        _call(adapter, 'reconcile')
        self.assertTrue(adapter.observe().ambiguous)
        self.assertGreater(adapter._quarantine_epoch, old_epoch)
        self.model.clock.advance(5)
        _call(adapter, 'reconcile')
        self.assertFalse(adapter.observe().ambiguous)
        self.assertEqual(adapter.recovery_record["result"], "cleared by relaxation")
        replacement.close()

    def test_crash_before_timeout_classification_and_untrusted_state_fail_closed(self):
        # Simulate a process crash immediately after marking, before any timeout
        # handler could have written a quarantine classification.
        dispatch = self.adapter._write_started(fields={"on": {"on": True}}, element=resource_id(200))
        self.adapter._write_finished(dispatch)
        record = self.journal.load(self.adapter._recovery_key)
        self.assertFalse(record["quarantined"])
        self.adapter._recovery_loaded = False
        self.adapter._load_recovery()
        self.assertTrue(self.adapter.observe().ambiguous)
        self.model.clock.advance(10000)
        _call(self.adapter, 'reconcile')
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertEqual(self.adapter.recovery_record["result"], "cleared by relaxation")
        self.assertIsNone(self.adapter.read_frame()["frame"])
        Path(self.directory.name, self.adapter._recovery_key + ".json").write_text("truncated")
        self.adapter._recovery_loaded = False
        self.adapter._load_recovery()
        self.assertTrue(self.adapter._recovery_bad)
        self.assertTrue(self.adapter.observe().ambiguous)

    def test_journal_rejects_unsafe_directory_and_torn_replacement(self):
        os.chmod(self.directory.name, 0o755)
        with self.assertRaises(ValueError):
            self.journal.load(self.adapter._recovery_key)
        os.chmod(self.directory.name, 0o700)
        Path(self.directory.name, self.adapter._recovery_key + ".pending").write_text("partial")
        with self.assertRaises(ValueError):
            self.journal.load(self.adapter._recovery_key)


class HueR4Regressions(ErrorAssertions, unittest.TestCase):
    def setUp(self):
        self.adapter, self.fake, self.bridge = make_hue()
        _call(self.adapter, 'refresh', "health")
        _call(self.adapter, 'refresh', "layout")

    def test_every_sent_field_delivery_warning_is_allowlisted_for_on_and_off(self):
        fields = ("on.on", "dimming.brightness", "color.xy", "color_temperature.mirek", "dynamics.duration")
        for field in fields:
            self.fake.write_reply = lambda identity: ClipReply(207, dict(errors=[dict(description=(
                f"device (light) has communication issues, command (.{field}) may not have effect"))],
                data=[dict(rid=identity, rtype="light")]))
            with self.assertLogs("service.adapters.hue", level="WARNING") as logs:
                _call(self.adapter, 'set_power', field != "on.on", colour={"ct": 370})
            self.assertEqual(len(logs.output), 3)
            self.assertTrue(all(line.endswith(":clip-delivery-warning") for line in logs.output))
        self.assertEqual(len(self.fake.commands), 15)

    def test_strip_end_tolerance_is_one_percent_of_the_height(self):
        end = next(c for c in self.fake.area()["channels"] if c["channel_id"] == 7)
        end["position"]["z"] = -.99
        _call(self.adapter, 'refresh', "layout")
        self.assertEqual(self.adapter.read_layout().status, "ready")
        end["position"]["z"] = -.9898
        _call(self.adapter, 'refresh', "layout")
        self.assertEqual(self.adapter.read_layout().reason, "invalid-layout")

    def test_location_rendering_metadata_does_not_invalidate_geometry(self):
        area = self.fake.area()
        area["locations"] = dict(service_locations=[dict(service={"rid": resource_id(100), "rtype": "entertainment"},
                                                         positions=[dict(x=0, y=0, z=-1)], equalization_factor=1)])
        _call(self.adapter, 'refresh', "layout")
        before = self.adapter.read_layout()
        area["locations"]["service_locations"][0].update(equalization_factor=.5, metadata={"synthetic": True})
        self.fake.event(self.bridge, dict(id=area["id"], type=area["type"], locations=area["locations"]))
        self.assertEqual(self.adapter.read_layout(), before)
        area["locations"]["service_locations"][0]["positions"][0]["x"] = .1
        self.fake.event(self.bridge, dict(id=area["id"], type=area["type"], locations=area["locations"]))
        self.assertEqual(self.adapter.read_layout().status, "unavailable")

    def test_bridge_can_be_retired_and_recreated_without_splitting_an_active_controller(self):
        self.bridge.close()
        replacement = HueBridge(self.fake)
        self.assertFalse(replacement.direct_paired)
        self.assertRefused("device-unreachable", lambda: _call(self.adapter, 'set_power', False))
        self.bridge.close()  # a retired reference cannot evict its replacement
        self.assertRefused("bad-request", lambda: HueBridge(self.fake))
        replacement.close()

    def test_health_power_or_brightness_divergence_cancels_without_restoration(self):
        _call(self.adapter, 'apply_colours', frame_for(self.adapter))
        commands = len(self.fake.commands)
        self.fake.resources["light"][0]["on"]["on"] = False
        _call(self.adapter, 'refresh', "current")
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertEqual(len(self.fake.commands), commands)

        self.assertRefused("deadline-exceeded", lambda: _call(self.adapter, 'apply_colours', frame_for(self.adapter)))
        _call(self.adapter, 'apply_colours', frame_for(self.adapter), start=True)
        self.assertEqual(len(self.fake.commands), commands + 3)
        self.assertTrue(all(c.fields["on"]["on"] for c in self.fake.commands))
        self.fake.resources["light"][1]["dimming"]["brightness"] = 1
        _call(self.adapter, 'refresh', "current")
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertEqual(len(self.fake.commands), commands + 3)


    def test_duplicate_event_loss_notifies_the_controller_before_return(self):
        _call(self.adapter, 'apply_colours', frame_for(self.adapter))
        self.bridge.ingest_event("same-event", [])
        notifications = []
        self.adapter._on_cancel = lambda outcome: notifications.append((outcome.cancelled, self.bridge._lock._is_owned()))
        self.bridge.ingest_event("same-event", [])
        self.assertEqual(notifications, [(True, False)])
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_stream_crash_retains_the_complete_control_evidence_row(self):
        with tempfile.TemporaryDirectory(prefix="hue-stream-journal-test-") as directory:
            os.chmod(directory, 0o700)
            self.bridge._recovery = HueRecoveryJournal(directory)
            send = self.fake.send
            def uncertain(*args, **kwargs):
                send(*args, **kwargs)
                raise TimeoutError()
            self.fake.send = uncertain
            self.assertRefused("ambiguous-command", lambda: _call(self.adapter, 'apply_colours', frame_for(self.adapter)))
            self.assertTrue(self.bridge._recovery.load(self.adapter._recovery_key)["quarantined"])
            self.adapter._recovery_loaded = False
            self.adapter._load_recovery()
            self.fake.event(self.bridge, dict(id=self.adapter.binding.area,
                type="entertainment_configuration", status="active"))
            colour = self.fake.resources["light"][0].pop("color")
            _call(self.adapter, 'reconcile')
            self.assertTrue(self.adapter.observe().ambiguous)
            self.fake.resources["light"][0]["color"] = colour
            _call(self.adapter, 'reconcile')
            self.assertFalse(self.adapter.observe().ambiguous)
            self.assertIsNone(self.adapter.read_frame()["frame"])
            self.bridge.close()

    def test_send_side_expiry_before_first_byte_is_not_sent(self):
        with HueTLSFake() as fake:
            transport = fake.attach(HueHTTPS(fake.endpoint, bridge_id=fake.bridge_id,
                bridge_mac=fake.bridge_mac, context=fake.context,
                load_credentials=lambda: dict(application_key="synthetic-test-only", client_key="00" * 16)))
            original = transport._connection
            def connection(timeout):
                result = original(timeout)
                connect = result.connect
                def expired():
                    connect()
                    result._deadline = time.monotonic() - 1
                result.connect = expired
                return result
            transport._connection = connection
            self.assertRefused("device-unreachable", lambda: transport.request(
                "PUT", "/clip/v2/resource/light/" + resource_id(200), {"on": {"on": False}}))
            self.assertFalse(transport._exchange.sent)

    def test_worker_cannot_transmit_after_its_absolute_send_deadline(self):
        from service.adapters.hue import _Exchange
        exchange = _Exchange()
        transport = HueHTTPS(load_credentials=lambda: dict(
            application_key="synthetic-test-only", client_key="00" * 16))
        with patch.object(transport, "_connection") as connect:
            transport._perform("PUT", "/clip/v2/resource/light/" + resource_id(200), {"on": {"on": False}},
                timeout=1, application_key=None, exchange=exchange, drain_deadline=time.monotonic() + 33,
                send_deadline=time.monotonic() - 1)
            connect.assert_not_called()
        self.assertEqual(exchange.error, "deadline-exceeded")
        self.assertFalse(exchange.sent)
        self.assertTrue(exchange.done.is_set())

    def test_pre_send_caller_timeout_fences_a_still_connecting_worker(self):
        with HueTLSFake() as fake:
            transport = fake.attach(HueHTTPS(fake.endpoint, bridge_id=fake.bridge_id,
                bridge_mac=fake.bridge_mac, context=fake.context,
                load_credentials=lambda: dict(application_key="synthetic-test-only", client_key="00" * 16)))
            entered, finish = threading.Event(), threading.Event()
            original = transport._connection
            def connection(timeout):
                result = original(timeout)
                connect = result.connect
                def delayed():
                    entered.set()
                    if not finish.wait(2):
                        raise AssertionError("connect watchdog")
                    connect()
                result.connect = delayed
                return result
            transport._connection = connection
            try:
                self.assertRefused("deadline-exceeded", lambda: transport.request(
                    "PUT", "/clip/v2/resource/light/" + resource_id(200), {"on": {"on": False}}, timeout=.01))
                self.assertTrue(entered.wait(2))
                self.assertFalse(transport._exchange.sent)
            finally:
                finish.set()
                self.assertTrue(transport._exchange.done.wait(2))
            self.assertFalse(transport._exchange.sent)

    def test_socket_linger_is_set_and_verified_before_tls_and_send(self):
        steps = []
        class Socket:
            def settimeout(self, timeout):
                pass
            def setsockopt(self, level, option, value):
                steps.append((level, option, value))
                self.value = value
            def getsockopt(self, *args):
                return self.value
            def close(self):
                pass
        class Context:
            def wrap_socket(self, sock, **kwargs):
                self_test.assertEqual(steps, [(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))])
                return sock
        self_test = self
        connection = _BridgeHTTPSConnection("127.0.0.1", bridge_id=HueTLSFake.bridge_id,
                                            deadline=time.monotonic() + 2, context=Context())
        with patch("service.adapters.hue.http.client.HTTPConnection.connect", lambda c: setattr(c, "sock", Socket())):
            connection.connect()
        self.assertTrue(connection.abortive)
        refused = _BridgeHTTPSConnection("127.0.0.1", bridge_id=HueTLSFake.bridge_id,
                                         deadline=time.monotonic() + 2, context=Context())
        sock = Socket()
        sock.getsockopt = lambda *args: struct.pack("ii", 0, 0)
        with patch("service.adapters.hue.http.client.HTTPConnection.connect", lambda c: setattr(c, "sock", sock)):
            with self.assertRaises(OSError):
                refused.connect()

    def test_tls_fixture_uses_no_external_certificate_command(self):
        with patch("subprocess.run", side_effect=AssertionError("no certificate CLI in tests")):
            with HueTLSFake() as fake:
                transport = fake.attach(HueHTTPS(fake.endpoint, bridge_id=fake.bridge_id,
                    bridge_mac=fake.bridge_mac, context=fake.context,
                    load_credentials=lambda: dict(application_key="synthetic-test-only", client_key="00" * 16)))
                self.assertEqual(transport.request("GET", "/clip/v2/resource/light").status, 200)

    def test_drain_deadline_aborts_real_tls_reader_and_closes_all_wrappers(self):
        now = [0]
        with HueTLSFake() as fake:
            transport = fake.attach(HueHTTPS(fake.endpoint, bridge_id=fake.bridge_id,
                bridge_mac=fake.bridge_mac, context=fake.context,
                load_credentials=lambda: dict(application_key="synthetic-test-only", client_key="00" * 16)))
            fake.before_read = lambda: now.__setitem__(0, 33)
            with patch("service.adapters.hue.time.monotonic", side_effect=lambda: now[0]):
                self.assertRefused("ambiguous-command", lambda: transport.request(
                    "PUT", "/clip/v2/resource/light/" + resource_id(200), {"on": {"on": False}}, drain_deadline=33))
            self.assertTrue(transport._exchange.done.wait(2))
            self.assertTrue(transport._exchange.closed)
            self.assertEqual(transport._exchange.closed_at, 33)

    def test_abortive_close_verifies_a_real_socket_descriptor_and_tls_file_wrapper(self):
        # Local IPC needs no TCP bind. Events control the deadline transition;
        # this asserts ordering/descriptor state, not a wall-clock speed budget.
        now, connections, linger, errors = [0], [], [], []
        received, respond = threading.Event(), threading.Event()
        with HueTLSFake() as fake:
            client, peer = socket.socketpair()
            descriptor = client.fileno()
            def serve():
                try:
                    with fake._server_context.wrap_socket(peer, server_side=True) as tls:
                        tls.settimeout(3)
                        raw = b""
                        while b"\r\n\r\n" not in raw:
                            raw += tls.recv(4096)
                        received.set()
                        if not respond.wait(3):
                            raise AssertionError("IPC peer watchdog")
                        try:
                            tls.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}')
                        except OSError:
                            pass  # the client may already have aborted at D
                except Exception as error:
                    errors.append(type(error).__name__)
                    received.set()
            transport = HueHTTPS(bridge_id=fake.bridge_id, bridge_mac=fake.bridge_mac, context=fake.context,
                load_credentials=lambda: dict(application_key="synthetic-test-only", client_key="00" * 16))
            create = transport._connection
            def connection(timeout):
                result = create(timeout)
                connect = result.connect
                def verified():
                    connect()
                    linger.append(result.sock.getsockopt(socket.SOL_SOCKET, socket.SO_LINGER, 8))
                result.connect = verified
                connections.append(result)
                return result
            transport._connection = connection
            outcomes = []
            def request():
                try:
                    transport.request("PUT", "/clip/v2/resource/light/" + resource_id(200),
                                      {"on": {"on": False}}, drain_deadline=33)
                except AdapterError as error:
                    outcomes.append(error.word)
            server, worker = threading.Thread(target=serve), threading.Thread(target=request)
            with patch("service.adapters.hue.time.monotonic", side_effect=lambda: now[0]), patch(
                    "service.adapters.hue.http.client.HTTPConnection.connect", lambda c: setattr(c, "sock", client)):
                server.start()
                worker.start()
                try:
                    self.assertTrue(received.wait(3))
                    self.assertEqual(errors, [])
                    now[0] = 33
                finally:
                    respond.set()
                    worker.join(3)
                    server.join(3)
            self.assertFalse(server.is_alive() or worker.is_alive())
            self.assertEqual(outcomes, ["ambiguous-command"])
            self.assertEqual(linger, [struct.pack("ii", 1, 0)])
            self.assertTrue(transport._exchange.closed)
            self.assertTrue(connections[0].response_wrapper.isclosed())
            self.assertEqual(connections[0].opened_socket.fileno(), -1)
            with self.assertRaises(OSError):
                os.fstat(descriptor)

    def test_control_waiters_coalesce_and_latest_look_gets_the_permit(self):
        real_lock = threading.Lock()
        arrivals = [threading.Event(), threading.Event()]
        class Lock:
            count = 0
            def acquire(self, **kwargs):
                index = self.count
                self.count += 1
                arrivals[index].set()
                return real_lock.acquire(**kwargs)
            def release(self):
                real_lock.release()
        self.adapter._control_lock = Lock()
        failures = []
        def write(on):
            try:
                _call(self.adapter, 'set_power', on)
            except AdapterError as error:
                failures.append(error.word)
        real_lock.acquire()
        first = threading.Thread(target=write, args=(True,))
        last = threading.Thread(target=write, args=(False,))
        first.start()
        self.assertTrue(arrivals[0].wait(2))
        last.start()
        self.assertTrue(arrivals[1].wait(2))
        real_lock.release()
        first.join(2)
        last.join(2)
        self.assertFalse(first.is_alive() or last.is_alive())
        self.assertEqual(failures, ["deadline-exceeded"])
        self.assertEqual(len(self.fake.commands), 3)
        self.assertTrue(all(c.fields["on"]["on"] is False for c in self.fake.commands))

    def test_scheduled_observation_precedes_an_already_waiting_mutation(self):
        order, failures = [], []
        def wait(name, observation=None):
            try:
                with self.bridge._lane(self.fake.clock().mono + 2, observation=observation, mutation=not observation):
                    order.append(name)
            except Exception as error:
                failures.append(type(error).__name__)
        self.bridge._io_lock.acquire()
        mutation = threading.Thread(target=wait, args=("mutation",))
        observation = threading.Thread(target=wait, args=("observation", "current"))
        mutation.start()
        try:
            with self.bridge._permit:
                self.assertTrue(self.bridge._permit.wait_for(lambda: len(self.bridge._waiters) == 1, 2))
            observation.start()
            with self.bridge._permit:
                self.assertTrue(self.bridge._permit.wait_for(lambda: len(self.bridge._waiters) == 2, 2))
        finally:
            self.bridge._io_lock.release()
            mutation.join(2)
            observation.join(2)
        self.assertEqual(failures, [])
        self.assertEqual(order, ["observation", "mutation"])

    def test_waiting_stop_cancels_before_wait_then_sends_its_look(self):
        _call(self.adapter, 'apply_colours', frame_for(self.adapter))
        real_lock, queued = threading.Lock(), threading.Event()
        class Lock:
            def acquire(self, **kwargs):
                queued.set()
                return real_lock.acquire(**kwargs)
            def release(self):
                real_lock.release()
        self.adapter._control_lock = Lock()
        failures = []
        def stop():
            try:
                _call(self.adapter, 'set_power', False)
            except AdapterError as error:
                failures.append(error.word)
        real_lock.acquire()
        worker = threading.Thread(target=stop)
        worker.start()
        try:
            self.assertTrue(queued.wait(2))
            self.assertIsNone(self.adapter.read_frame()["frame"])
            self.assertEqual(self.fake.commands, [])
            self.assertRefused("deadline-exceeded", lambda: _call(self.adapter, 'apply_colours', frame_for(self.adapter)))
        finally:
            real_lock.release()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(len(self.fake.commands), 3)

    def test_event_loss_discards_an_explicit_start_queued_before_the_loss(self):
        _call(self.adapter, 'apply_colours', frame_for(self.adapter))
        lock, queued = threading.Lock(), threading.Event()
        class Lock:
            def acquire(self, **kwargs):
                queued.set()
                return lock.acquire(**kwargs)
            def release(self):
                lock.release()
        self.adapter._control_lock = Lock()
        errors = []
        def start():
            try:
                _call(self.adapter, 'apply_colours', frame_for(self.adapter), start=True)
            except AdapterError as error:
                errors.append(error.word)
        lock.acquire()
        worker = threading.Thread(target=start)
        worker.start()
        try:
            self.assertTrue(queued.wait(2))
            self.bridge.event_lost()
            _call(self.adapter, 'refresh', "current")
        finally:
            lock.release()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, ["deadline-exceeded"])
        self.assertEqual(len(self.fake.frames), 1)
        self.assertIsNone(self.adapter.read_frame()["frame"])


class HueShutdownTests(unittest.TestCase):
    def test_failed_middle_save_does_not_skip_later_saves_or_any_locks(self):
        self.check_shutdown_failures({1})

    def test_shutdown_counts_each_failed_save_without_values(self):
        self.check_shutdown_failures({0, 1})

    def check_shutdown_failures(self, failures):
        with tempfile.TemporaryDirectory(prefix="hue-shutdown-test-") as directory, \
                patch("socket.socket", side_effect=AssertionError("fakes only")):
            os.chmod(directory, 0o700)
            journal, model = HueRecoveryJournal(directory), HueBridgeFake()
            bridge = HueBridge(model, clock=model.clock, wait=model.clock.advance, recovery=journal)
            notified, adapters = [], []
            for index, element in enumerate(model.binding.elements):
                binding = replace(model.binding, area=resource_id(10 + index), elements=(replace(element, id=0),))
                adapter = HueAdapter(AdapterConfig("area-" + str(index), "hue"), bridge=bridge, binding=binding,
                    on_cancel=lambda outcome, index=index: notified.append(index))
                adapter._load_recovery()
                adapter._save_recovery()
                adapter._suspicion_k, adapter._last_suspicion_wall = index + 1, 1234.0
                adapters.append(adapter)
            keys = [a._recovery_key for a in adapters]
            before = [(Path(directory) / (key + ".json")).read_bytes() for key in keys]
            save, attempted = journal.save, []
            def fail_selected(key, record):
                index = keys.index(key)
                attempted.append(index)
                if index in failures:
                    raise OSError("private exception must never be logged")
                return save(key, record)
            with patch.object(journal, "save", side_effect=fail_selected), \
                    self.assertLogs("service.adapters.hue", level="WARNING") as logs:
                with self.assertRaises(AdapterError) as error:
                    bridge.close()
            self.assertEqual(error.exception.word, "persistence-failed")
            self.assertEqual(attempted, [0, 1, 2])
            self.assertEqual(bridge.shutdown_errors, len(failures))
            self.assertEqual([r.getMessage() for r in logs.records],
                             ["hue-shutdown-errors count=" + str(len(failures))])
            self.assertTrue(bridge._closed)
            self.assertEqual(notified, [0, 1, 2])
            self.assertEqual(journal._locks, {})
            # Reacquire every record and physical-output lock in this process.
            replacement = HueRecoveryJournal(directory)
            for index, adapter in enumerate(adapters):
                record = replacement.load(keys[index], outputs=adapter._output_keys)
                replacement.close(keys[index])
                if index in failures:
                    self.assertEqual((Path(directory) / (keys[index] + ".json")).read_bytes(), before[index])
                else:
                    self.assertEqual(record["backoff"]["k"], index + 1)
            bridge.close()  # retirement remains idempotent after a reported error


if __name__ == "__main__":
    unittest.main()
