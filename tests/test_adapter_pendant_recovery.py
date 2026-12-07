"""Pendant crash/recovery, cancellation and ownership properties."""

from copy import deepcopy
from dataclasses import asdict, replace
import json
import os
import sys
import time
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from service.adapters.base import AdapterError, ColourFrame, DispatchContext, PlaySettings, Sample, revision
from service.adapters.pendant import PendantAdapter
from service.adapters.memory import ManualClock
from test_adapter_pendant import Fixture, Receipt, profile


class PendantRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.f = Fixture(self).ready()

    def clear_off_uncertainty(self):
        self.f.uncertain()
        self.assertIsNone(self.f.recover().error)

    def test_existing_formula_pending_journal_survives_nonphysical_config_flags(self):
        f = self.f
        f.uncertain()
        saved = deepcopy(f.store.value)
        self.assertEqual(saved["binding"], revision([f.binding.host, f.binding.port,
            [d.public() for d in f.binding.devices], f.binding.topics, asdict(f.adapter._profile)]))
        restored = PendantAdapter(replace(f.adapter.config, house_enabled=True, listed_only=True),
            f.binding, clock=f.clock, mqtt_module=f.mqtt, recovery_store=f.store, recovery_profile=f.adapter._profile)
        self.addCleanup(restored.close)
        restored._load()
        self.assertFalse(restored._journal_untrusted)
        self.assertEqual(restored._pending, saved["pending"])
        self.assertTrue(restored._pending)
        self.assertIsNotNone(restored.snapshot().quarantine)
        self.assertEqual(f.store.value, saved)

    def test_suspected_late_write_ends_running_foreign_none_no_look_and_recovers_again(self):
        f = self.f
        self.clear_off_uncertainty()
        state = dict(running=True, last_end=None)
        def foreign():
            if state["running"]:
                state.update(running=False, last_end=dict(reason="foreign", look="none"))
        f.adapter.set_on_foreign(foreign)
        f.call("refresh", "health")
        frame = ColourFrame(0, PlaySettings(), (Sample("up", dict(ct=370)), Sample("down", dict(ct=370))))
        self.assertIsNone(f.call("apply_colours", frame).error)
        before = len(f.client.calls)
        epoch = f.adapter._epoch
        with self.assertLogs("service.adapters.pendant", level="WARNING") as logs:
            f.observation("up", on=False)
        self.assertEqual(state, dict(running=False, last_end=dict(reason="foreign", look="none")))
        self.assertIn("pendant.suspected-late-write light=pendant k=1", logs.output[0])
        self.assertEqual(len(f.client.calls), before)
        self.assertGreater(f.adapter.snapshot().quarantine.epoch, epoch)
        self.assertEqual(f.store.value["k"], 1)
        self.assertEqual(f.store.value["incidents"][-1]["code"], "suspected-late-write")
        # The same off observation, including recovery's baseline, is one incident.
        f.observation("up", on=False)
        self.assertEqual(f.adapter._k, 1)
        epoch = f.adapter.snapshot().quarantine.epoch
        f.clock.advance(f.adapter._window())
        f.call("reconcile", epoch=epoch)
        f.observation("up", on=False)
        f.observation("down")
        self.assertIsNone(f.call("reconcile", epoch=epoch).error)
        self.assertIsNone(f.adapter.snapshot().quarantine)
        self.assertFalse(state["running"])
        # A later away/back transition cannot re-count this cleared command.
        f.observation("up", on=True)
        f.observation("up", on=False)
        self.assertEqual(f.adapter._k, 1)
        self.assertIsNone(f.adapter.snapshot().quarantine)

    def test_matching_new_explicit_intent_is_not_a_suspicion(self):
        f = self.f
        self.clear_off_uncertainty()
        f.call("refresh", "health")
        self.assertIsNone(f.call("set_power", False).error)
        f.observation("up", on=False)
        self.assertIsNone(f.adapter.snapshot().quarantine)
        self.assertEqual(f.adapter._k, 0)

    def test_backoff_two_four_eight_cap_and_long_s_not_shortened(self):
        f = self.f
        f.uncertain()
        normal = f.adapter._profile.window(2)
        for k, expected in ((1, 2 * normal), (2, 4 * normal), (3, 8 * normal), (20, 600)):
            f.adapter._k = k
            self.assertEqual(f.adapter._window(), expected)
        f.adapter._profile = profile(deferred=700)
        self.assertEqual(f.adapter._window(), f.adapter._profile.window(2))

    def test_k_persists_restart_uses_fresh_monotonic_origin_and_resets_after_24_hours(self):
        f = self.f
        self.clear_off_uncertainty()
        with self.assertLogs("service.adapters.pendant", level="WARNING"):
            f.observation("up", on=False)
        stored = deepcopy(f.store.value)
        self.assertEqual(stored["k"], 1)
        restarted = Fixture(self, store=f.store).ready()
        self.assertEqual(restarted.adapter._k, 1)
        self.assertIsNotNone(restarted.adapter.snapshot().quarantine)
        self.assertEqual(restarted.adapter._suspicion_mono, 0)
        restarted.clock.wall += 1000000  # wall jumps do not reset backoff
        restarted.call("tick")
        self.assertEqual(restarted.adapter._k, 1)
        restarted.clock.advance(86399)
        restarted.call("tick")
        self.assertEqual(restarted.adapter._k, 1)
        restarted.clock.advance(1)
        restarted.call("tick")
        self.assertEqual(restarted.adapter._k, 0)
        self.assertEqual(restarted.store.value["k"], 0)

    def test_uncertain_connectivity_never_migrates_or_clears_on_ack_health_or_time(self):
        f = self.f
        f.uncertain()
        epoch = f.adapter.snapshot().quarantine.epoch
        self.assertEqual(f.adapter.configure_connection(mode="direct", fallback=True).error, "ha-unbound")
        f.clock.advance(1000)
        f.call("tick")
        f.call("refresh", "health")
        f.call("pairing_start")
        self.assertEqual(f.adapter.snapshot().quarantine.epoch, epoch)
        self.assertIsNone(f.adapter.snapshot().reconciliation)

    def test_no_profile_599_refused_then_explicit_power_clears(self):
        f = Fixture(self, recovery_profile=False).ready()
        f.uncertain()
        started = f.clock().mono
        f.drain()
        f.call("tick")  # replacement client, never replay the old OFF
        f.clock.advance(599 - (f.clock().mono - started))
        f.call("refresh", "health")
        self.assertEqual(f.call("set_power", True).error, "ambiguous-command")
        self.assertEqual(f.adapter.truth().connection["blocked"], "ambiguous-command")
        self.assertEqual(f.client.calls, [])
        f.clock.advance(1)
        self.assertIsNone(f.call("set_power", True, colour=dict(ct=370), owner_intent=True).error)
        self.assertEqual([body["state"] for _, body, _ in f.client.calls], ["ON", "ON"])
        self.assertIsNone(f.adapter.snapshot().quarantine)
        self.assertEqual(f.adapter.truth().state, "ready")
        self.assertFalse(f.store.value["quarantined"])
        self.assertEqual(f.store.value["pending"], {})

    def test_no_profile_restart_preserves_unretired_journal_without_replay(self):
        for persisted_classification in (False, True):
            with self.subTest(persisted_classification=persisted_classification):
                f = Fixture(self, recovery_profile=False).ready()
                f.uncertain()
                if persisted_classification:
                    f.drain()
                self.assertEqual(f.store.value["quarantined"], persisted_classification)
                self.assertTrue(f.store.value["pending"])  # durable pre-send crash marker
                pending = deepcopy(f.store.value["pending"])
                f.adapter.close()
                restarted = Fixture(self, recovery_profile=False, store=f.store).ready()
                self.assertFalse(restarted.adapter._journal_failed)
                self.assertEqual(restarted.adapter._pending, pending)
                self.assertIsNotNone(restarted.adapter.snapshot().quarantine)
                restarted.clock.advance(86400)
                self.assertIsNone(restarted.call("tick").error)
                self.assertIsNone(restarted.call("refresh", "health").error)
                restarted.observation("up", on=False)
                restarted.observation("down", on=False)
                epoch = restarted.adapter.snapshot().quarantine.epoch
                self.assertEqual(restarted.call("reconcile", epoch=epoch).error, "ambiguous-command")
                self.assertEqual(restarted.client.calls, [])
                self.assertEqual(restarted.store.value["pending"], pending)
                self.assertTrue(restarted.store.value["quarantined"])
                self.assertIsNone(restarted.adapter.snapshot().reconciliation)
                self.assertIsNone(restarted.call("set_power", True, owner_intent=True).error)
                self.assertEqual(len(restarted.client.calls), 2)

    def test_no_profile_restart_inside_window_preserves_remaining_time(self):
        f = Fixture(self, recovery_profile=False).ready()
        f.uncertain()
        started = f.clock().mono
        f.drain()
        f.clock.advance(200 - (f.clock().mono - started))
        stored_start = f.store.value.get("no_profile_hold", {}).get("started")
        # No checkpoint at 200: same-boot monotonic and wall deltas must both
        # preserve the elapsed interval since the last durable drain checkpoint.
        f.adapter.close()
        restarted = Fixture(self, recovery_profile=False, store=f.store,
                            clock=ManualClock(f.clock().wall, f.clock().mono)).ready()
        restarted.clock.advance(399)
        restarted.call("refresh", "health")
        self.assertEqual(restarted.call("set_power", True).error, "ambiguous-command")
        self.assertEqual(restarted.client.calls, [])
        restarted.clock.advance(1)
        self.assertIsNone(restarted.call("set_power", True, owner_intent=True).error)
        self.assertEqual(len(restarted.client.calls), 2)
        self.assertEqual(stored_start, 1003)

    def test_no_profile_expired_window_waits_for_owner_intent_and_sends_one_new_full_state_batch(self):
        f = Fixture(self, recovery_profile=False).ready()
        f.uncertain()
        f.drain()
        f.call("tick")
        f.clock.advance(600)
        f.call("tick")
        f.call("refresh", "health")
        f.call("pairing_start")
        f.observation("up", on=False)
        f.observation("down", on=False)
        epoch = f.adapter.snapshot().quarantine.epoch
        self.assertEqual(f.call("reconcile", epoch=epoch).error, "ambiguous-command")
        self.assertEqual(f.call("apply_step", PlaySettings(), .25).error, "ambiguous-command")
        frame = ColourFrame(0, PlaySettings(), (Sample("up", dict(ct=370)), Sample("down", dict(ct=370))))
        self.assertEqual(f.call("apply_colours", frame).error, "ambiguous-command")
        self.assertEqual(f.call("correct_bare_on", "up").error, "ambiguous-command")
        self.assertEqual(f.client.calls, [])
        self.assertEqual(f.adapter.truth().connection["blocked"], "ambiguous-command")
        self.assertTrue(f.store.value["quarantined"])
        # A plain/default power call is background work, even after expiry.
        self.assertEqual(f.call("set_power", True, colour=dict(ct=370)).error, "ambiguous-command")
        self.assertEqual(f.client.calls, [])
        self.assertIsNone(f.call("set_power", True, colour=dict(ct=370), owner_intent=True).error)
        self.assertEqual(len(f.client.calls), 2)
        self.assertTrue(all(body["state"] == "ON" and "brightness" in body
                            and ("color" in body or "color_temp" in body) for _, body, _ in f.client.calls))
        f.call("tick")
        self.assertEqual(len(f.client.calls), 2)
        self.assertIsNone(f.adapter.snapshot().quarantine)

    def test_no_profile_backwards_and_forward_wall_jumps_never_clear_early(self):
        for jump in (-300, 100000):
            with self.subTest(jump=jump):
                f = Fixture(self, recovery_profile=False).ready()
                f.uncertain()
                started = f.clock().mono
                f.drain()
                f.call("tick")
                f.clock.advance(599 - (f.clock().mono - started))
                f.call("tick")  # durable one-second remainder before the jump
                f.clock.wall += jump
                f.call("refresh", "health")
                self.assertEqual(f.call("set_power", True).error, "ambiguous-command")
                self.assertEqual(f.client.calls, [])
                # The conservative backwards correction may lengthen the wait.
                f.call("tick")
                f.clock.advance(1)
                f.call("refresh", "health")
                self.assertIsNone(f.call("set_power", True, owner_intent=True).error)
                self.assertEqual(len(f.client.calls), 2)

    def test_no_profile_reboot_keeps_durable_remaining_and_expired_restart_stays_armed(self):
        f = Fixture(self, recovery_profile=False).ready()
        f.uncertain()
        started = f.clock().mono
        f.drain()
        f.clock.advance(200 - (f.clock().mono - started))
        f.call("tick")
        self.assertEqual(f.store.value.get("no_profile_hold", {}).get("remaining"), 400)
        f.adapter.close()
        with patch("service.adapters.pendant._boot_marker", return_value="synthetic-new-boot"):
            rebooted = Fixture(self, recovery_profile=False, store=f.store,
                               clock=ManualClock(f.clock().wall + 100000, 0)).ready()
        self.assertEqual(rebooted.adapter._hold_remaining(rebooted.clock()), 400)
        self.assertEqual(rebooted.call("set_power", True).error, "ambiguous-command")
        rebooted.clock.advance(400)
        rebooted.call("tick")
        rebooted.adapter.close()
        with patch("service.adapters.pendant._boot_marker", return_value="synthetic-third-boot"):
            expired = Fixture(self, recovery_profile=False, store=f.store).ready()
        self.assertEqual(expired.adapter.truth().connection["blocked"], "ambiguous-command")
        self.assertEqual(expired.client.calls, [])
        self.assertIsNone(expired.call("set_power", False, stop=True, owner_intent=True).error)
        self.assertEqual([body["state"] for _, body, _ in expired.client.calls], ["OFF", "OFF"])

    def test_no_profile_clearing_save_failure_keeps_old_quarantine_and_sends_nothing(self):
        f = Fixture(self, recovery_profile=False).ready()
        f.uncertain()
        f.drain()
        f.call("tick")
        f.clock.advance(600)
        f.call("refresh", "health")
        pending = deepcopy(f.store.value["pending"])
        f.store.fail = True
        self.assertEqual(f.call("set_power", True, owner_intent=True).error, "internal")
        self.assertIsNotNone(f.adapter.snapshot().quarantine)
        self.assertEqual(f.store.value["pending"], pending)
        self.assertEqual(f.client.calls, [])

    def test_failed_abort_proof_keeps_drain_and_quarantine(self):
        f, old = self.f, self.f.client
        old.socket().close = lambda: None
        f.uncertain()
        self.assertFalse(f.adapter._drain["aborted"])
        f.clock.advance(1000)
        self.assertEqual(f.call("tick").error, "ambiguous-command")
        self.assertTrue(f.adapter.snapshot().dispatches[-1].draining)
        self.assertEqual(len(f.mqtt.clients), 1)

    def test_linger_failure_never_enables_output(self):
        f = Fixture(self)
        original = f.mqtt.Client
        def create(**kwargs):
            client = original(**kwargs)
            def fail(*args):
                raise OSError("synthetic failure")
            client._socket.setsockopt = fail
            return client
        f.mqtt.Client = create
        f.call("refresh", "health")
        result = f.call("set_power", True)
        self.assertEqual(result.outcome, "not-sent")
        self.assertEqual(f.client.calls, [])
        self.assertFalse(f.adapter.pairing_status())

    def test_no_connection_is_not_sent_other_post_handoff_errors_are_uncertain(self):
        f = self.f
        f.client.script = [Receipt(rc=4)]
        result = f.call("set_power", False)
        self.assertEqual((result.outcome, result.error, result.components),
                         ("not-sent", "mqtt-disconnected", ("not-sent", "not-sent")))
        self.assertEqual(f.client.queued, [])
        self.assertIsNone(f.adapter.snapshot().quarantine)
        f.client.script = [Receipt(rc=7)]
        self.assertEqual(f.call("set_power", False).outcome, "uncertain")

    def test_both_paho_writes_accepted_but_late_fence_retains_acceptance_accounting(self):
        f = self.f
        f.client.script = [Receipt(published=True), Receipt(published=True)]
        count = 0
        def fence_after_lower():
            nonlocal count
            count += 1
            if count == 2:
                f.clock.advance(3)
        f.client.on_publish_hook = fence_after_lower
        result = f.call("set_power", False)
        self.assertEqual((result.outcome, result.error, result.cancelled, result.components),
                         ("accepted", "deadline-exceeded", True, ("accepted", "accepted")))
        self.assertEqual(f.adapter.snapshot().dispatches[-1].outcome, "accepted")
        self.assertIsNone(result.frame)

    def test_unrelated_or_old_reports_and_malformed_payloads_do_not_qualify(self):
        f = self.f
        f.uncertain()
        epoch = f.adapter.snapshot().quarantine.epoch
        f.drain()
        f.clock.advance(f.adapter._window())
        f.call("tick")
        f.observation("up")  # before observation request
        f.call("reconcile", epoch=epoch)
        f.client.message(f.binding.topics[0], b'{"state":"OFF","state":"ON"}')
        f.observation("down")
        self.assertEqual(f.call("reconcile", epoch=epoch).error, "device-unreachable")
        self.assertIsNotNone(f.adapter.snapshot().quarantine)

    def test_recovery_save_failure_and_new_epoch_fence_never_clear_old_epoch(self):
        f = self.f
        f.uncertain()
        epoch = f.adapter.snapshot().quarantine.epoch
        f.drain()
        f.clock.advance(f.adapter._window())
        f.call("tick")
        f.call("reconcile", epoch=epoch)
        f.observation("up")
        f.observation("down")
        f.store.fail = True
        self.assertEqual(f.call("reconcile", epoch=epoch).error, "ambiguous-command")
        self.assertIsNotNone(f.adapter.snapshot().quarantine)
        f.store.fail = False
        with f.adapter._lock:
            f.adapter._quarantine_now()
        self.assertEqual(f.call("reconcile", epoch=epoch).error, "deadline-exceeded")

    def test_durable_pre_marker_deadline_sends_nothing_and_late_save_cannot_be_overtaken(self):
        f = self.f
        entered, release = Event(), Event()
        def slow():
            entered.set()
            release.wait(2)
        f.store.hook = slow
        context = DispatchContext(f.clock().mono + .04, lambda: True)
        before = time.monotonic()
        try:
            result = f.adapter.set_power(False, context=context)
            self.assertLess(time.monotonic() - before, .5)
            self.assertEqual((result.outcome, result.error), ("not-sent", "deadline-exceeded"))
            self.assertTrue(entered.is_set())
            self.assertEqual(f.client.calls, [])
            self.assertEqual(f.call("set_power", True).outcome, "not-sent")
            self.assertFalse(f.adapter._store_job["done"].is_set())
        finally:
            release.set()
            f.adapter._store_job["done"].wait(1)
        self.assertFalse(f.store.value.get("pending"))

    def test_stop_cancels_before_waiting_and_snapshots_do_not_wait_for_transport(self):
        f = self.f
        with f.adapter._lane:
            f.adapter._busy = True
        generation = f.adapter.snapshot().generation
        context = DispatchContext(f.clock().mono + .04, lambda: True)
        result = []
        worker = Thread(target=lambda: result.append(f.adapter.set_power(False, stop=True, context=context)))
        worker.start()
        try:
            end = time.monotonic() + 1
            while f.adapter.snapshot().generation == generation and time.monotonic() < end:
                time.sleep(.001)
            before = time.monotonic()
            self.assertGreater(f.adapter.snapshot().generation, generation)
            f.adapter.truth()
            self.assertLess(time.monotonic() - before, .1)
            worker.join(1)
            self.assertEqual((result[0].outcome, result[0].error, result[0].cancelled),
                             ("not-sent", "deadline-exceeded", True))
        finally:
            with f.adapter._lane:
                f.adapter._busy = False
                f.adapter._lane.notify_all()
            worker.join(1)

    def test_listed_only_tick_and_reconcile_are_completely_inert(self):
        f = Fixture(self, listed_only=True)
        with patch("service.adapters.pendant._private_read", side_effect=AssertionError()):
            f.call("tick")
            self.assertEqual(f.call("reconcile", epoch=1).error, "listed-only")
            self.assertEqual(f.mqtt.clients, [])
            self.assertEqual(f.store.value, {})

    def test_credential_symlink_hardlink_directory_mode_and_owner_refuse_before_client(self):
        f = Fixture(self)
        link = f.directory / "authority-link"
        link.symlink_to(f.authority)
        f.adapter._binding = replace(f.binding, credential_file=link)
        self.assertEqual(f.call("refresh", "health").error, "not-paired")
        f.adapter._binding = f.binding
        hardlink = f.directory / "authority-hardlink"
        os.link(f.authority, hardlink)
        self.assertEqual(f.call("refresh", "health").error, "not-paired")
        self.assertEqual(f.mqtt.clients, [])
        other = Fixture(self)
        other.directory.chmod(0o755)
        self.assertEqual(other.call("refresh", "health").error, "not-paired")
        other.directory.chmod(0o700)

    def test_capture_reconciliation_and_dispatches_never_include_transport_or_authority(self):
        f = self.f
        self.clear_off_uncertainty()
        public = repr((f.adapter.events, f.adapter.snapshot().reconciliation,
                       f.adapter.snapshot().dispatches, f.adapter.pendant_snapshot()))
        for forbidden in (str(f.authority), "synthetic-fixture", "z2m/example", "0x0200000000000001"):
            self.assertNotIn(forbidden, public)

    def test_corrupt_or_binding_incompatible_journal_is_never_repaired_by_tick(self):
        for value in (dict(corrupt=True), dict(self.f.adapter._journal(), binding="0" * 64)):
            f = Fixture(self)
            f.store.value = deepcopy(value)
            f.ready()
            self.assertIsNotNone(f.adapter.snapshot().quarantine)
            f.call("tick")
            self.assertEqual(f.store.value, value)
            self.assertEqual(f.call("set_power", False).outcome, "not-sent")

    def test_oversize_foreign_set_still_cancels_without_parsing_or_a_look(self):
        f = self.f
        f.client.message(f.binding.topics[0] + "/set", b"x" * 5000)
        self.assertEqual(f.foreign, 1)
        self.assertEqual(f.client.calls, [])

    def test_complete_old_reports_do_not_renew_a_reconciliation_observation(self):
        f = self.f
        f.uncertain()
        epoch = f.adapter.snapshot().quarantine.epoch
        f.drain()
        f.clock.advance(f.adapter._window())
        f.call("tick")
        f.call("reconcile", epoch=epoch)
        f.observation("up")
        f.observation("down")
        f.clock.advance(30.0001)
        self.assertEqual(f.call("reconcile", epoch=epoch).error, "device-unreachable")
        self.assertIsNotNone(f.adapter.snapshot().quarantine)
        self.assertIsNone(f.adapter._read_started)

    def test_settled_colour_divergence_cancels_and_transition_reports_are_unclassified(self):
        f = self.f
        frame = ColourFrame(0, PlaySettings(),
            (Sample("up", dict(hue=30, sat=100)), Sample("down", dict(hue=30, sat=100))))
        self.assertIsNone(f.call("apply_colours", frame).error)
        f.observation("up", hue=10, brightness=203)
        self.assertEqual(f.foreign, 0)
        f.clock.advance(2)
        f.observation("up", hue=30.05, brightness=203)
        self.assertEqual(f.foreign, 0)
        f.observation("up", hue=180, brightness=203)
        self.assertEqual(f.foreign, 1)
        self.assertEqual(len(f.client.calls), 2)

    def test_loop_stop_is_bounded_background_work_and_socket_remains_fenced(self):
        f = self.f
        release = Event()
        f.client.loop_stop = lambda: release.wait(2)
        f.uncertain()
        self.assertTrue(f.client.socket().closed)
        f.clock.advance(33)
        before = time.monotonic()
        try:
            result = f.adapter.tick(context=DispatchContext(f.clock().mono + .04, lambda: True))
            self.assertLess(time.monotonic() - before, .5)
            self.assertEqual(result.error, "ambiguous-command")
            self.assertTrue(f.adapter.snapshot().dispatches[-1].draining)
            self.assertEqual(len(f.mqtt.clients), 1)
        finally:
            release.set()
            f.adapter._retire_job["done"].wait(1)
        self.assertIsNone(f.call("tick").error)
        self.assertIsNotNone(f.adapter.snapshot().quarantine)

    def test_foreign_cancellation_fences_output_already_waiting_for_a_permit(self):
        f = self.f
        with f.adapter._lane:
            f.adapter._busy = True
        result = []
        worker = Thread(target=lambda: result.append(f.call("set_power", True)))
        worker.start()
        end = time.monotonic() + 1
        while f.adapter._ticket < 2 and time.monotonic() < end:
            time.sleep(.001)
        f.client.message(f.binding.topics[0] + "/set", dict(state="OFF"))
        with f.adapter._lane:
            f.adapter._busy = False
            f.adapter._lane.notify_all()
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertEqual((result[0].outcome, result[0].error), ("not-sent", "deadline-exceeded"))
        self.assertEqual(f.client.calls, [])

    def test_production_dependency_profile_rejects_proxies_and_unreviewed_paho(self):
        cases = (("2.1.0", object()), ("2.2.0", object()),
                 ("2.2.1", None), ("2.3.0", None), ("2.2.0rc1", None),
                 ("2.2", None), ("2.1.0 ", None), ("2.10.0", None),
                 ("3.0.0", None), ("unreviewed-library-value", None))
        for paired in (False, True):
            for version, socks in cases:
                with self.subTest(paired=paired, version=version, proxy=socks is not None):
                    f = Fixture(self)
                    if paired:
                        # Preserve previously validated authority across transport
                        # retirement; dependency checks must create no new client.
                        f.ready()
                        self.assertTrue(f.adapter._abort())
                        f.mqtt.clients.clear()
                    f.adapter._mqtt_module = None
                    f.mqtt.socks = socks
                    package = SimpleNamespace(__version__=version, client=f.mqtt)
                    root = SimpleNamespace(mqtt=package)
                    with patch.dict(sys.modules, {"paho": root, "paho.mqtt": package,
                            "paho.mqtt.client": f.mqtt}), patch.object(f.mqtt, "Client",
                            wraps=f.mqtt.Client) as client, self.assertLogs(
                            "service.adapters.pendant", level="WARNING") as logs:
                        for _ in range(3):  # scheduler retries must not flood the journal
                            result = f.call("refresh", "health")
                            self.assertEqual((result.outcome, result.error), ("not-sent", "unsupported"))
                        client.assert_not_called()
                    category = "reviewed" if version in {"2.1.0", "2.2.0"} else "other"
                    self.assertEqual([record.getMessage() for record in logs.records],
                                     ["pendant.unsupported-mqtt-library version-class=" + category])
                    self.assertEqual([record.levelname for record in logs.records], ["WARNING"])
                    self.assertTrue(all(record.exc_info is None and record.stack_info is None
                                        for record in logs.records))
                    self.assertEqual(f.mqtt.clients, [])
                    truth = f.adapter.truth()
                    # Contract §2 evaluates not-paired before unsupported. A
                    # local dependency check cannot invent broker authorization.
                    state, blocked = ("unsupported", "unsupported") if paired else ("unpaired", "not-paired")
                    self.assertEqual((truth.state, truth.connection["blocked"]), (state, blocked))
                    self.assertEqual(truth.paired, paired)
                    self.assertFalse(truth.reachable)
                    self.assertIsNone(truth.connection["active"])
                    self.assertFalse(f.adapter.observe().supported)
                    self.assertEqual(f.adapter.owner_intent_truth(), truth)
                    self.assertEqual(f.call("set_power", False).error, blocked)

    def test_is_connected_alone_never_renews_successful_broker_health(self):
        f = self.f
        f.client.ack_health = False
        original = f.adapter.observe().direct_health
        f.clock.advance(30.0001)
        self.assertTrue(f.client.is_connected())
        result = f.adapter.refresh("health", context=DispatchContext(f.clock().mono + .04, lambda: True))
        self.assertEqual(result.error, "deadline-exceeded")
        self.assertEqual(f.adapter.observe().direct_health, original)
        self.assertFalse(f.adapter.truth().reachable)
        f.clock.advance(5)
        f.client.ack_health = True
        self.assertIsNone(f.call("refresh", "health").error)
        self.assertEqual(f.adapter.truth().state, "ready")

    def test_epoch_change_before_reconciliation_storage_lock_cannot_retire_new_marker(self):
        f = self.f
        f.uncertain()
        epoch = f.adapter.snapshot().quarantine.epoch
        f.drain()
        f.clock.advance(f.adapter._window())
        f.call("tick")
        f.call("reconcile", epoch=epoch)
        f.observation("up")
        f.observation("down")
        original_lock = f.adapter._journal_lock
        class Race:
            armed = True
            def __enter__(self):
                if self.armed:
                    self.armed = False
                    with f.adapter._lock:
                        f.adapter._quarantine_now()
                    f.adapter._save()
                return original_lock.__enter__()
            def __exit__(self, *args):
                return original_lock.__exit__(*args)
        f.adapter._journal_lock = Race()
        self.assertEqual(f.call("reconcile", epoch=epoch).error, "deadline-exceeded")
        self.assertGreater(f.store.value["epoch"], epoch)
        self.assertTrue(f.store.value["quarantined"])
        self.assertTrue(f.store.value["pending"])

    def test_closed_socket_retirement_and_exact_drain_then_s_boundaries(self):
        f = self.f
        f.uncertain()
        epoch = f.adapter.snapshot().quarantine.epoch
        old = f.client
        self.assertEqual(old.socket().fileno(), -1)
        f.clock.advance(29.999)  # original deadline 3 + D 30, not 30 after abort
        self.assertIsNone(f.call("tick").error)
        self.assertIsNotNone(f.adapter._drain)
        f.clock.advance(33 - f.clock().mono)
        self.assertIsNone(f.call("tick").error)
        self.assertIsNone(f.adapter._drain)
        self.assertIsNone(f.adapter._client)
        self.assertTrue(old.stopped)
        self.assertFalse(f.adapter._journal_failed)
        self.assertEqual(f.adapter._recover_after, f.clock().mono + f.adapter._window())
        f.call("tick")  # establish new client, without advancing the manual clock
        for _ in range(2):
            self.assertEqual(f.call("reconcile", epoch=epoch).error, "ambiguous-command")
            f.observation("up")
            f.observation("down")
        self.assertEqual(f.client.calls, [])
        f.clock.advance(f.adapter._window() - .001)
        self.assertEqual(f.call("reconcile", epoch=epoch).error, "ambiguous-command")
        self.assertIsNotNone(f.adapter.snapshot().quarantine)
        f.clock.advance(f.adapter._recover_after - f.clock().mono)
        self.assertIsNone(f.call("reconcile", epoch=epoch).error)
        self.assertEqual(len(f.client.calls), 2)

    def test_get_waits_for_async_handoff_and_timeout_resets_read(self):
        f = self.f
        f.uncertain()
        epoch = f.adapter.snapshot().quarantine.epoch
        f.drain()
        f.clock.advance(f.adapter._window())
        f.call("tick")
        f.client.script = [Receipt(published=False)]
        before = time.monotonic()
        result = f.adapter.reconcile(epoch=epoch, context=DispatchContext(f.clock().mono + .04, lambda: True))
        self.assertLess(time.monotonic() - before, .5)
        self.assertEqual(result.error, "device-unreachable")
        self.assertIsNone(f.adapter._read_started)
        self.assertEqual(len(f.client.calls), 1)
        self.assertIsNone(f.call("reconcile", epoch=epoch).error)
        f.observation("up")
        f.observation("down")
        self.assertIsNone(f.call("reconcile", epoch=epoch).error)
        self.assertIsNone(f.adapter.snapshot().quarantine)

    def test_observation_cannot_bridge_disconnect_or_lamp_offline(self):
        for interruption in ("disconnect", "offline"):
            with self.subTest(interruption=interruption):
                f = Fixture(self).ready()
                f.uncertain()
                epoch = f.adapter.snapshot().quarantine.epoch
                f.drain()
                f.clock.advance(f.adapter._window())
                f.call("tick")
                self.assertIsNone(f.call("reconcile", epoch=epoch).error)
                f.observation("up")
                self.assertEqual(set(f.adapter._reports), {"up"})
                if interruption == "disconnect":
                    f.client.lose()
                    # The unresolved command taints that client. Retire it and
                    # establish a new session; it must not reuse observations.
                    self.assertIsNone(f.call("tick").error)
                    self.assertIsNone(f.call("tick").error)
                else:
                    f.client.message(f.binding.topics[0] + "/availability", b"offline")
                    f.client.message(f.binding.topics[0] + "/availability", b"online")
                self.assertIsNone(f.adapter._read_started)
                self.assertEqual(f.adapter._reports, {})
                self.assertEqual(f.adapter._report_times, {})
                f.observation("down")
                self.assertIsNone(f.call("reconcile", epoch=epoch).error)  # new /get only
                self.assertIsNotNone(f.adapter.snapshot().quarantine)
                f.observation("down")
                self.assertEqual(f.call("reconcile", epoch=epoch).error, "device-unreachable")
                f.observation("up")
                self.assertIsNone(f.call("reconcile", epoch=epoch).error)
                self.assertIsNone(f.adapter.snapshot().quarantine)

    def test_new_quarantine_resets_old_recovery_deadline_until_new_drain_and_window(self):
        f = self.f
        self.clear_off_uncertainty()
        previous = f.adapter._recover_after
        epoch = f.adapter._epoch
        self.assertLessEqual(previous, f.clock().mono)
        f.uncertain()
        self.assertGreater(f.adapter._epoch, epoch)
        self.assertEqual(f.adapter._recover_after, float("inf"))
        epoch = f.adapter._epoch
        self.assertEqual(f.call("reconcile", epoch=epoch).error, "ambiguous-command")
        f.drain()
        self.assertEqual(f.adapter._recover_after, f.clock().mono + f.adapter._window())
        f.clock.advance(f.adapter._window() - .001)
        self.assertEqual(f.call("reconcile", epoch=epoch).error, "ambiguous-command")
        self.assertIsNotNone(f.adapter.snapshot().quarantine)

    def test_unchanged_report_matching_already_effective_cleared_off_never_resuspects(self):
        f = self.f
        self.assertIsNone(f.call("set_power", True, colour=dict(hue=30, sat=100)).error)
        f.clock.advance(4)
        f.uncertain()
        epoch = f.adapter.snapshot().quarantine.epoch
        f.drain()
        f.clock.advance(f.adapter._window())
        f.call("tick")
        self.assertIsNone(f.call("reconcile", epoch=epoch).error)
        f.observation("up", on=False)
        f.observation("down", on=False)
        self.assertIsNone(f.call("reconcile", epoch=epoch).error)
        self.assertFalse(f.adapter._clearance[-1]["consumed"])
        for lamp in ("up", "down", "up"):
            f.observation(lamp, on=False)
        self.assertEqual(f.adapter._k, 0)
        self.assertIsNone(f.adapter.snapshot().quarantine)

    def test_lower_no_connection_preserves_upper_accounting_without_quarantine(self):
        f = self.f
        f.client.script = [Receipt(), Receipt(rc=4)]
        result = f.call("set_power", False)
        self.assertEqual((result.outcome, result.error, result.components),
                         ("known-partial", "mqtt-disconnected", ("accepted", "not-sent")))
        self.assertIsNone(f.adapter.snapshot().quarantine)
        self.assertFalse(f.store.value["pending"])
        self.assertIsNone(f.adapter.pendant_snapshot()["sent"])

    def test_queued_output_keeps_only_newest_intent(self):
        f = self.f
        with f.adapter._lane:
            f.adapter._busy = True
        start = f.adapter._ticket
        results = {}
        older_done = Event()
        def send(key, ct):
            frame = ColourFrame(0, PlaySettings(), (Sample("up", dict(ct=ct)), Sample("down", dict(ct=ct))))
            results[key] = f.call("apply_colours", frame)
            if key == "old":
                older_done.set()
        older = Thread(target=send, args=("old", 370))
        newer = Thread(target=send, args=("new", 427))
        def await_ticket(ticket):
            end = time.monotonic() + 1
            while f.adapter._ticket < ticket and time.monotonic() < end:
                time.sleep(.001)
            self.assertGreaterEqual(f.adapter._ticket, ticket)
        try:
            older.start()
            await_ticket(start + 1)
            newer.start()
            await_ticket(start + 2)
            # Prove supersession itself, before either writer can obtain the
            # permit. A later rate-limit refusal cannot satisfy this assertion.
            self.assertTrue(older_done.wait(.5), "superseded output retained while permit is busy")
            self.assertEqual(f.client.calls, [])
        finally:
            with f.adapter._lane:
                f.adapter._busy = False
                f.adapter._lane.notify_all()
            older.join(4)
            if newer.ident is not None:
                newer.join(4)
        self.assertFalse(older.is_alive() or newer.is_alive())
        self.assertEqual((results["old"].outcome, results["old"].error), ("not-sent", "deadline-exceeded"))
        self.assertIsNone(results["new"].error)
        self.assertEqual([p["color_temp"] for _, p, _ in f.client.calls], [427, 427])

    def test_storage_overtake_guard_refuses_second_job_even_when_second_store_would_finish(self):
        f = self.f
        entered, release = Event(), Event()
        calls = []
        def first_only_slow():
            calls.append(1)
            if len(calls) == 1:
                entered.set()
                release.wait(2)
        f.store.hook = first_only_slow
        context = DispatchContext(f.clock().mono + .04, lambda: True)
        try:
            with self.assertRaises(AdapterError):
                f.adapter._store_call("save", f.adapter._journal(), context=context)
            self.assertTrue(entered.is_set())
            with self.assertRaises(AdapterError) as refused:
                f.adapter._store_call("save", f.adapter._journal(),
                    context=DispatchContext.from_receipt(f.clock(), lambda: True))
            self.assertEqual(refused.exception.word, "deadline-exceeded")
            self.assertEqual(len(calls), 1)
        finally:
            release.set()
            f.adapter._store_job["done"].wait(1)

    def test_bare_on_correction_uncertainty_is_durable_and_recovers_without_replay(self):
        f = self.f
        f.client.script = [Receipt(rc=7)]
        result = f.call("correct_bare_on", "down")
        self.assertEqual((result.outcome, result.components), ("uncertain", ("uncertain",)))
        self.assertEqual(next(iter(f.store.value["pending"].values()))["payloads"],
                         [None, dict(color_temp=427, transition=2)])
        restarted = Fixture(self, store=f.store).ready()
        self.assertIsNotNone(restarted.adapter.snapshot().quarantine)
        self.assertIsNone(f.recover().error)
        self.assertTrue(all(not topic.endswith("/set") for topic, _, _ in f.client.calls))

    def test_pair_correction_uncertainty_keeps_both_targets_durable_without_replay(self):
        for accepted_first in (False, True):
            with self.subTest(accepted_first=accepted_first):
                f = Fixture(self).ready()
                old = f.client
                old.script = ([Receipt()] if accepted_first else []) + [Receipt(rc=7)]
                result = f.call("correct_bare_on", ("up", "down"))
                expected = ("accepted", "uncertain") if accepted_first else ("uncertain", "not-sent")
                self.assertEqual((result.outcome, result.components), ("uncertain", expected))
                self.assertEqual(next(iter(f.store.value["pending"].values()))["payloads"],
                                 [dict(color_temp=427, transition=2)] * 2)
                restarted = Fixture(self, store=f.store).ready()
                self.assertFalse(restarted.adapter._journal_failed)
                self.assertIsNotNone(restarted.adapter.snapshot().quarantine)
                self.assertEqual(len(old.calls), 2 if accepted_first else 1)
                self.assertIsNone(f.recover().error)
                self.assertTrue(all(not topic.endswith("/set") for topic, _, _ in f.client.calls))
                self.assertEqual(len(old.calls), 2 if accepted_first else 1)


if __name__ == "__main__":
    unittest.main()
