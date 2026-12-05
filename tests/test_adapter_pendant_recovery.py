"""Pendant crash/recovery, cancellation and ownership properties."""

from copy import deepcopy
from dataclasses import replace
import json
import os
import sys
import time
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from service.adapters.base import ColourFrame, DispatchContext, PlaySettings, Sample
from service.adapters.pendant import PendantAdapter
from test_adapter_pendant import Fixture, Receipt, profile


class PendantRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.f = Fixture(self).ready()

    def clear_off_uncertainty(self):
        self.f.uncertain()
        self.assertIsNone(self.f.recover().error)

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

    def test_queue_full_is_not_sent_other_post_handoff_errors_are_uncertain(self):
        f = self.f
        f.client.script = [Receipt(rc=15)]
        result = f.call("set_power", False)
        self.assertEqual((result.outcome, result.components), ("not-sent", ("not-sent", "not-sent")))
        self.assertIsNone(f.adapter.snapshot().quarantine)
        f.client.script = [Receipt(rc=4)]
        self.assertEqual(f.call("set_power", False).outcome, "uncertain")

    def test_both_paho_writes_accepted_but_late_fence_retains_acceptance_accounting(self):
        f = self.f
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
        for version, socks in (("2.1.0", object()), ("3.0.0", None)):
            f = Fixture(self)
            f.adapter._mqtt_module = None
            f.mqtt.socks = socks
            package = SimpleNamespace(__version__=version, client=f.mqtt)
            root = SimpleNamespace(mqtt=package)
            with patch.dict(sys.modules, {"paho": root, "paho.mqtt": package, "paho.mqtt.client": f.mqtt}):
                result = f.call("refresh", "health")
            self.assertEqual((result.outcome, result.error), ("not-sent", "unsupported"))
            self.assertEqual(f.mqtt.clients, [])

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


if __name__ == "__main__":
    unittest.main()
