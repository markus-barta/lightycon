"""Deterministic recovery lifecycle and private direct transport boundaries."""

from copy import deepcopy
from dataclasses import asdict, replace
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

from service.adapters.base import AdapterConfig, AdapterError, ColourFrame, PlaySettings, Sample, revision
from service.adapters.memory import ManualClock
from service.adapters.wled import WledAdapter, WledMissingMap, WledPending, WledThrottle, WledTransport
from service.adapters.wled_io import RecoveryJournal, WledHttpBinding, _HttpAttempt
from fakes.wled_calls import call as fixture_call
from fakes.wled_fake import WledFake, MISSING_MAP_PAGE, MISSING_MAP_RESPONSE
from test_adapter_interface import ErrorAssertions, _call as dispatch_call


class ControlledAttempt:
    def __init__(self, clock, deadline):
        self.clock, self.drain_until = clock, deadline + 30
        self.closure_verified = False
        self.closed_at = None
        self.callbacks = []
        self.done = False
        self.value = None
        self.error = None
        self.aborts = 0

    def add_done_callback(self, callback):
        if self.done:
            callback(self)
        else:
            self.callbacks.append(callback)

    def result(self):
        if self.error:
            raise self.error
        return self.value

    def reply(self, value):
        self.value = value
        self.closed_at, self.closure_verified = self.clock().mono, True
        self.done = True
        callbacks, self.callbacks = self.callbacks, []
        for callback in callbacks:
            callback(self)

    def abort(self):
        self.aborts += 1
        self.error = TimeoutError()
        self.reply(None)


class ControlledBinding(WledHttpBinding):
    """Explicit fake of the reviewed profile; no socket can be opened."""
    def __init__(self, fake):
        super().__init__(mono=lambda: fake.clock().mono)
        self.fake = fake
        self.pending = False
        self.crash = False

    def __call__(self, method, path, body=None, *, deadline, is_current):
        if method == "POST" and self.crash:
            raise SystemExit()  # after durable mark, before timeout accounting
        value = self.fake.request(method, path, body, deadline=deadline, is_current=is_current)
        if method == "POST" and self.pending:
            self.last_attempt = ControlledAttempt(self.fake.clock, deadline)
            self.fake.clock.advance(max(0, deadline-self.fake.clock().mono))
            raise WledPending(self.last_attempt)
        return value


class RecoveryTests(ErrorAssertions, unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        os.chmod(self.directory.name, 0o700)
        self.path = Path(self.directory.name).resolve() / "recovery.json"
        self.journal = RecoveryJournal(self.path, create=True)
        self.fake = WledFake()
        self.binding = ControlledBinding(self.fake)
        self.adapter = self.make_adapter()
        self.adapter._save_recovery()  # explicit fixture commissioning
        fixture_call(self.adapter, 'refresh', "layout")

    def tearDown(self):
        self.journal.close()
        self.directory.cleanup()

    def make_adapter(self):
        return WledAdapter(AdapterConfig("strip", "wled"), journal=self.journal,
            transport=WledTransport(self.binding, clock=self.fake.clock, wait=self.fake.clock.advance))

    def frame(self, **settings):
        layout = self.adapter.read_layout()
        return ColourFrame(0, PlaySettings(**settings), tuple(Sample(p["id"], dict(hue=0, sat=100))
                           for p in layout.path["points"]), layout.revision)

    def uncertain(self):
        self.binding.pending = True
        self.assertRefused("ambiguous-command", lambda: fixture_call(self.adapter, 'apply_colours', self.frame()))
        return self.adapter.quarantine_status()

    def finish_relaxation(self):
        attempt = self.binding.last_attempt
        self.fake.clock.advance(max(0, attempt.drain_until-self.fake.clock().mono))
        self.assertFalse(fixture_call(self.adapter, 'reconcile'))  # abort starts S, no read
        self.assertEqual(attempt.aborts, 1)
        self.fake.clock.advance(3)
        self.assertTrue(fixture_call(self.adapter, 'reconcile'))
        self.binding.pending = False

    def monitor(self, brightness=80):
        self.adapter.cancel()
        fixture_call(self.adapter, 'refresh', "layout", force=True)
        self.binding.pending = True
        self.assertRefused("ambiguous-command", lambda: fixture_call(self.adapter, 'apply_colours', self.frame(brightness=brightness)))
        self.fake.state["bri"] = 22
        self.finish_relaxation()

    def suspect(self, brightness=204):
        self.fake.state.update(on=True, bri=brightness)
        self.fake.state["seg"][0].update(on=True, bri=255)
        fixture_call(self.adapter, 'refresh', "layout", force=True)
        return self.adapter.quarantine_status()

    def finish_suspicion(self):
        self.fake.clock.advance(max(0, self.adapter._suspicion_until-self.fake.clock().mono))
        self.assertTrue(fixture_call(self.adapter, 'reconcile'))
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def restart(self, *, wall=50, mono=0):
        self.journal.close()
        self.journal = RecoveryJournal(self.path)
        self.fake.clock = ManualClock(wall=wall, mono=mono)
        self.binding = ControlledBinding(self.fake)
        self.adapter = self.make_adapter()
        return self.adapter

    def test_drain_keeps_single_lane_and_late_reply_reclassifies_without_publication(self):
        pending = self.uncertain()
        snapshot = self.adapter.snapshot()
        self.assertEqual((snapshot.dispatches[-1].outcome, snapshot.dispatches[-1].draining), ("uncertain", True))
        before = len(self.fake.requests)
        self.assertFalse(fixture_call(self.adapter, 'reconcile'))
        fixture_call(self.adapter, 'refresh', "effect-list", force=True)
        self.assertEqual(len(self.fake.requests), before)
        self.binding.last_attempt.reply(b'{"success":true}')
        snapshot = self.adapter.snapshot()
        record = snapshot.dispatches[-1]
        self.assertEqual((record.ordinal, record.epoch, record.outcome, record.draining, record.late_reply),
                         (pending.writes[0], pending.epoch, "accepted", False, True))
        self.assertEqual(snapshot.quarantine.epoch, pending.epoch)
        status = self.adapter.dispatch_status()
        self.assertEqual((status.outcome, status.cancelled), ("accepted", True))
        self.assertEqual(status.reclassified, ((pending.writes[0], "accepted"),))
        self.assertIsNotNone(self.adapter.quarantine_status())
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertFalse(fixture_call(self.adapter, 'reconcile'))  # reply alone is not a barrier
        self.fake.clock.advance(33)
        self.assertTrue(fixture_call(self.adapter, 'reconcile'))
        self.assertEqual(self.adapter.recovery_status()["clearance"]["method"], "cleared by relaxation")
        snapshot = self.adapter.snapshot()
        self.assertTrue(snapshot.reconciliation.cleared_by_relaxation)
        self.assertFalse(snapshot.reconciliation.ordered)
        self.assertTrue(snapshot.dispatches[-1].cleared_by_relaxation)
        self.assertEqual(self.journal.load()["monitor"], [])  # observed accepted; never a late-write signature
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertEqual(len([r for r in self.fake.requests if r[1] == "POST"]), 1)

    def test_late_application_refusal_is_classified_per_dispatch(self):
        self.uncertain()
        self.binding.last_attempt.reply({"error": 3})
        self.assertEqual(self.adapter.dispatch_status().outcome, "definitely-rejected")
        record = self.adapter.snapshot().dispatches[-1]
        self.assertEqual((record.outcome, record.late_reply, record.draining), ("definitely-rejected", True, False))
        self.assertTrue(self.adapter.observe().ambiguous)

    def test_gracefully_closed_late_acceptance_keeps_D_plus_S_then_allows_recovery(self):
        sock = SocketStub(b'HTTP/1.1 200 OK\r\nContent-Length: 16\r\n\r\n{"success":true}')
        receiving, release = threading.Event(), threading.Event()
        recv = sock.recv
        def held_recv(size):
            receiving.set()
            if not release.wait(5):
                raise AssertionError("reply barrier timed out")
            return recv(size)
        sock.recv = held_recv
        binding = WledHttpBinding(mono=lambda: self.fake.clock().mono)
        def caller_deadline(attempt, deadline):
            self.assertTrue(receiving.wait(5))
            self.fake.clock.advance(deadline-self.fake.clock().mono)
            raise WledPending(attempt)
        with patch.object(self.adapter.transport, "_request", binding), patch(
                "service.adapters.wled_io.socket.socket", return_value=sock), patch.object(
                _HttpAttempt, "wait", caller_deadline):
            try:
                self.assertRefused("ambiguous-command", lambda: fixture_call(self.adapter, 'apply_colours', self.frame()))
                attempt = binding.last_attempt
                release.set()
                attempt._thread.join(5)
            finally:
                release.set()
                if binding.last_attempt is not None:
                    binding.last_attempt.abort()
                    binding.last_attempt._thread.join(5)
        self.assertFalse(attempt._thread.is_alive())
        self.assertTrue(attempt.reply_validated)
        self.assertFalse(attempt.closure_verified)  # FIN is never abortive-close evidence
        self.assertEqual(self.adapter.dispatch_status().outcome, "accepted")
        self.assertTrue(self.adapter.observe().ambiguous)
        before = len(self.fake.requests)
        self.fake.clock.advance(max(attempt.drain_until, attempt.closed_at)+2.999-self.fake.clock().mono)
        self.assertFalse(fixture_call(self.adapter, 'reconcile'))
        self.assertEqual(len(self.fake.requests), before)
        self.fake.clock.advance(.001)
        self.assertTrue(fixture_call(self.adapter, 'reconcile'))
        self.assertEqual(self.journal.load()["monitor"], [])
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_malformed_late_reply_stays_uncertain_and_quarantined(self):
        self.uncertain()
        self.binding.last_attempt.reply({"success": False})
        self.assertEqual(self.adapter.dispatch_status().outcome, "uncertain")
        self.assertTrue(self.adapter.observe().ambiguous)
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_D_30_abort_then_S_3_and_full_evidence_started_after_window(self):
        self.uncertain()
        before = len(self.fake.requests)
        attempt = self.binding.last_attempt
        self.fake.clock.advance(29.999)
        self.assertFalse(fixture_call(self.adapter, 'reconcile'))
        self.assertEqual(attempt.aborts, 0)
        self.assertEqual(len(self.fake.requests), before)
        self.fake.clock.advance(attempt.drain_until-self.fake.clock().mono)
        self.assertFalse(fixture_call(self.adapter, 'reconcile'))
        closed = self.fake.clock().mono
        self.assertEqual(attempt.aborts, 1)
        self.fake.clock.advance(2.999)
        self.assertFalse(fixture_call(self.adapter, 'reconcile'))
        self.assertEqual(len(self.fake.requests), before)
        self.fake.clock.advance(closed+3-self.fake.clock().mono)
        self.assertTrue(fixture_call(self.adapter, 'reconcile'))
        reads = self.fake.requests[before:]
        self.assertEqual([r[2] for r in reads], ["/json/si", "/ledmap.json", "/json/si"])
        self.assertTrue(all(r[0] >= closed + 3 for r in reads))
        self.assertEqual(self.journal.load()["last_clearance"]["method"], "cleared by relaxation")

    def test_unverified_close_or_incomplete_evidence_cannot_clear(self):
        self.uncertain()
        attempt = self.binding.last_attempt
        self.fake.clock.advance(30)
        fixture_call(self.adapter, 'reconcile')
        self.fake.clock.advance(3)
        attempt.closure_verified = False
        self.assertFalse(fixture_call(self.adapter, 'reconcile'))
        attempt.closure_verified = True
        bri = self.fake.state.pop("bri")
        self.assertFalse(fixture_call(self.adapter, 'reconcile'))
        self.fake.state["bri"] = bri
        self.assertTrue(fixture_call(self.adapter, 'reconcile'))

    def test_external_owner_and_new_epoch_block_clearance(self):
        self.uncertain()
        self.fake.clock.advance(30)
        fixture_call(self.adapter, 'reconcile')
        self.fake.clock.advance(3)
        self.fake.info["live"] = True
        self.assertFalse(fixture_call(self.adapter, 'reconcile'))
        self.assertEqual(self.adapter.truth().connection["blocked"], "syncing")
        self.fake.info["live"] = False
        def changed(method, path, body):
            if path == "/json/si":
                self.adapter._epoch += 1
                self.adapter._quarantine = replace(self.adapter._quarantine, epoch=self.adapter._epoch)
        self.fake.hook = changed
        self.assertFalse(fixture_call(self.adapter, 'reconcile'))
        self.assertTrue(self.adapter.observe().ambiguous)

    def test_crash_before_timeout_restores_pending_and_restarts_delay_not_monotonic_time(self):
        self.fake.clock.advance(10000)
        fixture_call(self.adapter, 'refresh', "layout", force=True)
        self.binding.crash = True
        with self.assertRaises(SystemExit):
            fixture_call(self.adapter, 'apply_colours', self.frame())
        saved = self.journal.load()
        self.assertEqual(saved["pending"]["outcome"], "uncertain")
        self.assertEqual(saved["sequence"], 1)
        self.journal.close()
        self.journal = RecoveryJournal(self.path)
        self.fake.clock = ManualClock(wall=50, mono=0)
        self.binding = ControlledBinding(self.fake)
        restored = self.make_adapter()
        self.assertTrue(restored.observe().ambiguous)
        self.assertIsNone(restored.read_frame()["frame"])
        self.fake.clock.advance(2.999)
        self.assertFalse(fixture_call(restored, 'reconcile'))
        self.fake.clock.advance(.001)
        self.assertTrue(fixture_call(restored, 'reconcile'))
        self.assertIsNone(restored.read_frame()["frame"])
        previous = restored.recovery_status()["epoch"]
        fixture_call(restored, 'set_power', False)
        self.assertGreater(self.journal.load()["epoch"], previous)
        self.assertGreater(restored.dispatch_status().writes[-1], 1)

    def test_restart_quarantine_reports_ambiguity_before_first_contact(self):
        self.uncertain()
        self.restart()
        before = len(self.fake.requests)
        for elapsed in (0, 2.999):
            self.fake.clock.advance(elapsed)
            truth = self.adapter.truth()
            self.assertEqual((truth.state, truth.reachable, truth.connection["blocked"]),
                             ("offline", False, "ambiguous-command"))
            self.assertFalse(self.adapter.observe().guard_known)
            self.assertIsNone(self.adapter.observe().direct_health)
            self.assertFalse(fixture_call(self.adapter, 'reconcile'))
            self.assertRefused("ambiguous-command", lambda: fixture_call(self.adapter, 'set_power', False))
            self.assertEqual(len(self.fake.requests), before)
        self.fake.clock.advance(.001)
        self.assertTrue(fixture_call(self.adapter, 'reconcile'))
        self.assertFalse(self.adapter.observe().ambiguous)

    def test_existing_formula_pending_journal_survives_nonphysical_config_flags(self):
        self.uncertain()
        saved = self.journal.load()
        transport = WledTransport(self.binding, clock=self.fake.clock, wait=self.fake.clock.advance)
        self.assertEqual(saved["binding"], revision(dict(light="strip", segments=(0,), controller=transport.binding_id,
            http_peer=revision(dict(profile=transport.relaxation_profile, address=str(self.binding.address), port=self.binding.port)))))
        restored = WledAdapter(replace(self.adapter.config, house_enabled=True, listed_only=True, fallback=True),
            transport=transport, journal=self.journal)
        self.assertEqual(asdict(restored._journal_pending), saved["pending"])
        self.assertIsNotNone(restored.snapshot().quarantine)
        self.assertEqual(self.journal.load(), saved)

    def test_in_process_rebuild_preserves_draining_attempt_and_waits_S_after_its_abort(self):
        pending = self.uncertain()
        transport, attempt = self.adapter.transport, self.binding.last_attempt
        self.journal.close()
        self.journal = RecoveryJournal(self.path)
        self.adapter = WledAdapter(AdapterConfig("strip", "wled"), journal=self.journal, transport=transport)
        self.assertIs(transport._recoveries[pending.writes[0]], attempt)
        self.fake.clock.advance(attempt.drain_until-self.fake.clock().mono+10)
        before = len(self.fake.requests)
        self.assertFalse(fixture_call(self.adapter, 'reconcile'))
        self.assertEqual(attempt.aborts, 1)
        closed = attempt.closed_at
        self.assertEqual(closed, self.fake.clock().mono)
        self.assertEqual(len(self.fake.requests), before)
        self.fake.clock.advance(2.999)
        self.assertFalse(fixture_call(self.adapter, 'reconcile'))
        self.assertEqual(len(self.fake.requests), before)
        self.fake.clock.advance(.001)
        self.assertTrue(fixture_call(self.adapter, 'reconcile'))
        self.assertTrue(all(r[0] >= closed+3 for r in self.fake.requests[before:]))
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_clean_restart_preserves_epoch_and_dispatch_sequence(self):
        fixture_call(self.adapter, 'set_power', False)
        previous = self.journal.load()
        self.assertIsNone(previous["pending"])
        self.journal.close()
        self.journal = RecoveryJournal(self.path)
        self.binding = ControlledBinding(self.fake)
        restored = self.make_adapter()
        fixture_call(restored, 'refresh', "health")
        fixture_call(restored, 'set_power', True)
        self.assertGreater(self.journal.load()["epoch"], previous["epoch"])
        self.assertGreater(restored.dispatch_status().writes[-1], previous["sequence"])

    def test_adapter_construction_uses_only_cached_journal_and_no_io(self):
        with patch.object(self.journal, "save", side_effect=AssertionError("no storage writes")), patch.object(
                socket, "socket", side_effect=AssertionError("no sockets")):
            restored = self.make_adapter()
        self.assertIsNone(restored.quarantine_status())

    def test_pretransmission_persistence_failure_prevents_all_request_bytes(self):
        before = len([r for r in self.fake.requests if r[1] == "POST"])
        with patch.object(self.journal, "save", side_effect=OSError()):
            self.assertRefused("deadline-exceeded", lambda: fixture_call(self.adapter, 'apply_colours', self.frame()))
        self.assertEqual(len([r for r in self.fake.requests if r[1] == "POST"]), before)
        self.assertTrue(self.adapter.recovery_status()["storage_failed"])
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertEqual(self.adapter.dispatch_status().outcome, "not-sent")
        self.assertIsNone(self.adapter.quarantine_status())
        fixture_call(self.adapter, 'apply_colours', self.frame())
        self.assertFalse(self.adapter.recovery_status()["storage_failed"])
        self.assertEqual(self.adapter.dispatch_status().outcome, "accepted")

    def test_journal_io_holds_no_snapshot_lock_and_stop_cancels_before_disk_finishes(self):
        entered, release, cancelled = threading.Event(), threading.Event(), threading.Event()
        save = self.journal.save
        errors = []
        def delayed(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            return save(*args, **kwargs)
        def write():
            try: fixture_call(self.adapter, 'apply_colours', self.frame())
            except AdapterError as error: errors.append(error.word)
        def cancel():
            self.adapter.cancel()
            self.adapter.observe()
            self.adapter.read_frame()
            cancelled.set()
        with patch.object(self.journal, "save", side_effect=delayed):
            writer = threading.Thread(target=write)
            reader = threading.Thread(target=cancel)
            writer.start()
            try:
                self.assertTrue(entered.wait(5))
                reader.start()
                self.assertTrue(cancelled.wait(5))
            finally:
                release.set()
                writer.join(5)
                reader.join(5)
        self.assertFalse(writer.is_alive() or reader.is_alive())
        self.assertEqual(errors, ["deadline-exceeded"])
        self.assertFalse(any(r[1] == "POST" for r in self.fake.requests))

    def test_durable_commit_must_finish_before_original_dispatch_deadline(self):
        save = self.journal.save
        def late(*args, **kwargs):
            self.fake.clock.advance(3)
            return save(*args, **kwargs)
        with patch.object(self.journal, "save", side_effect=late):
            self.assertRefused("deadline-exceeded", lambda: fixture_call(self.adapter, 'apply_colours', self.frame()))
        self.assertTrue(self.adapter.recovery_status()["storage_failed"])
        self.assertFalse(any(r[1] == "POST" for r in self.fake.requests))
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertEqual(self.adapter.dispatch_status().outcome, "not-sent")
        self.assertIsNone(self.adapter.quarantine_status())
        fixture_call(self.adapter, 'set_power', False)
        self.assertFalse(self.adapter.recovery_status()["storage_failed"])
        self.assertFalse(self.fake.state["on"])

    def test_slow_actual_fsync_before_send_is_retryable_without_quarantine(self):
        sync = os.fsync
        def delayed(fd):
            self.fake.clock.advance(3.2)
            return sync(fd)
        with patch("service.adapters.wled_io.os.fsync", side_effect=delayed):
            self.assertRefused("deadline-exceeded", lambda: fixture_call(self.adapter, 'apply_colours', self.frame()))
        self.assertFalse(any(r[1] == "POST" for r in self.fake.requests))
        self.assertEqual(self.adapter.dispatch_status().outcome, "not-sent")
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertIsNone(self.adapter.quarantine_status())
        fixture_call(self.adapter, 'set_power', False)
        self.assertFalse(self.adapter.recovery_status()["storage_failed"])
        self.assertFalse(self.fake.state["on"])

    def test_crash_scratch_is_discarded_by_commit_rule_and_next_save_recovers(self):
        committed = self.journal.load()
        candidate = dict(committed, epoch=999)
        with patch("service.adapters.wled_io.os.replace", side_effect=OSError("synthetic crash")):
            with self.assertRaises(OSError):
                self.journal.save(candidate)
        self.assertTrue(self.path.with_name(self.path.name+".next").exists())
        self.journal.close()
        self.journal = RecoveryJournal(self.path)
        self.assertEqual(self.journal.load(), committed)
        self.adapter = self.make_adapter()
        fixture_call(self.adapter, 'refresh', "health")
        try:
            fixture_call(self.adapter, 'set_power', False)
        except AdapterError as error:
            self.fail(f"safe scratch must allow the next save: {error.word}")
        self.assertFalse(self.fake.state["on"])
        self.assertIsNone(self.journal.load()["pending"])
        self.assertFalse(self.adapter.observe().ambiguous)
        # A second restart uses the committed replacement, never the residue.
        self.journal.close()
        self.journal = RecoveryJournal(self.path)
        restored = self.make_adapter()
        self.assertIsNone(restored.quarantine_status())

    def test_same_process_retry_overwrites_only_safe_uncommitted_scratch(self):
        with patch("service.adapters.wled_io.os.fsync", side_effect=OSError("synthetic fsync failure")):
            self.assertRefused("deadline-exceeded", lambda: fixture_call(self.adapter, 'apply_colours', self.frame()))
        self.assertFalse(any(r[1] == "POST" for r in self.fake.requests))
        fixture_call(self.adapter, 'set_power', False)
        self.assertFalse(self.adapter.recovery_status()["storage_failed"])
        self.assertFalse(self.fake.state["on"])

    def test_unsafe_scratch_remains_untouched_and_cannot_authorize_send(self):
        scratch = self.path.with_name(self.path.name+".next")
        target = self.path.with_name("untouched.json")
        target.write_bytes(b"untouched")
        scratch.symlink_to(target)
        self.assertRefused("deadline-exceeded", lambda: fixture_call(self.adapter, 'apply_colours', self.frame()))
        self.assertEqual(target.read_bytes(), b"untouched")
        self.assertTrue(scratch.is_symlink())
        self.assertFalse(any(r[1] == "POST" for r in self.fake.requests))

    def test_accepted_frames_retire_durably_before_success_and_restart_without_monitor(self):
        for _ in range(5):
            fixture_call(self.adapter, 'apply_colours', self.frame())
            self.assertIsNone(self.journal.load()["pending"])
        self.assertEqual(len([r for r in self.fake.requests if r[1] == "POST"]), 5)
        self.assertIsNone(self.journal.load()["pending"])
        self.assertFalse(self.adapter.observe().ambiguous)
        self.journal.close()
        self.journal = RecoveryJournal(self.path)
        restored = self.make_adapter()
        self.assertFalse(restored.observe().ambiguous)
        self.assertIsNone(restored.read_frame()["frame"])
        fixture_call(restored, 'refresh', "health")
        fixture_call(restored, 'set_power', False)
        self.fake.state.update(on=True, bri=204)
        self.fake.state["seg"][0].update(on=True, bri=255)
        self.fake.clock.advance(10)
        fixture_call(restored, 'refresh', "health")
        self.assertFalse(restored.observe().ambiguous)
        self.assertFalse(restored.recovery_status()["suspected_late_write"])
        self.assertEqual(self.journal.load()["monitor"], [])
        fixture_call(restored, 'set_power', False)

    def test_clean_spatial_run_end_restarts_without_quarantine_or_startup_delay(self):
        fixture_call(self.adapter, 'apply_colours', self.frame())
        self.adapter.cancel()  # clean end without a closing look
        self.restart()
        self.assertIsNone(self.adapter.quarantine_status())
        fixture_call(self.adapter, 'refresh', "health")
        fixture_call(self.adapter, 'set_power', False)
        self.assertFalse(self.fake.state["on"])
        self.assertLess(self.fake.clock().mono, 3)

    def test_restored_recorded_acceptance_is_not_uncertain_or_monitored(self):
        records, save = [], self.journal.save
        def capture(value, **kwargs):
            records.append(deepcopy(value))
            return save(value, **kwargs)
        with patch.object(self.journal, "save", side_effect=capture):
            fixture_call(self.adapter, 'apply_colours', self.frame())
        accepted = records[0]
        accepted["pending"].update(outcome="accepted", components=["accepted"], cancelled=False)
        accepted["late"] = {str(accepted["sequence"]): "accepted"}
        self.journal.save(accepted)
        self.restart()
        self.assertIsNone(self.adapter.quarantine_status())
        self.assertEqual(self.adapter._journal_commands, [])
        self.assertEqual(self.adapter._monitors, [])
        fixture_call(self.adapter, 'refresh', "health")
        fixture_call(self.adapter, 'set_power', False)

    def test_retirement_save_failure_reports_delivered_off_as_accepted_and_logs_issue(self):
        save = self.journal.save
        def failed_retirement(value, **kwargs):
            if value["pending"] is None:
                raise OSError("synthetic private storage diagnostic")
            return save(value, **kwargs)
        with patch.object(self.journal, "save", side_effect=failed_retirement), self.assertLogs(
                "service.adapters.wled", level="WARNING") as log:
            fixture_call(self.adapter, 'set_power', False)
        self.assertFalse(self.fake.state["on"])
        self.assertEqual(self.adapter.dispatch_status().outcome, "accepted")
        self.assertTrue(self.adapter.recovery_status()["storage_failed"])
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertEqual(log.output, ["WARNING:service.adapters.wled:wled-retirement-save-failed light=strip"])
        fixture_call(self.adapter, 'set_power', True)
        self.assertFalse(self.adapter.recovery_status()["storage_failed"])
        self.assertIsNone(self.journal.load()["pending"])

    def test_retirement_timeout_retains_delivered_off_classification_and_fences_reply(self):
        save = self.journal.save
        def slow_retirement(value, **kwargs):
            if value["pending"] is None:
                self.fake.clock.advance(3)
            return save(value, **kwargs)
        with patch.object(self.journal, "save", side_effect=slow_retirement), self.assertLogs(
                "service.adapters.wled", level="WARNING"):
            result = dispatch_call(self.adapter, "set_power", False)
        self.assertEqual((result.outcome, result.error, result.cancelled, result.frame),
                         ("accepted", "deadline-exceeded", True, None))
        self.assertFalse(self.fake.state["on"])
        self.assertEqual(self.adapter.dispatch_status().outcome, "accepted")
        self.assertTrue(self.adapter.recovery_status()["storage_failed"])

    def test_retirement_failure_preserves_accepted_native_effect_reply(self):
        fixture_call(self.adapter, 'refresh', "effect-list")
        save = self.journal.save
        def failed_retirement(value, **kwargs):
            if value["pending"] is None:
                raise OSError()
            return save(value, **kwargs)
        with patch.object(self.journal, "save", side_effect=failed_retirement), self.assertLogs(
                "service.adapters.wled", level="WARNING"):
            frame = fixture_call(self.adapter, 'play_effect', "wled:1", PlaySettings())
        self.assertEqual(frame["sent"]["effect"]["id"], "wled:1")
        self.assertEqual(self.fake.state["seg"][0]["fx"], 1)
        self.assertEqual(self.adapter.dispatch_status().outcome, "accepted")

    def test_retirement_timeout_retains_acceptance_and_fences_frame_and_effect_reply(self):
        fixture_call(self.adapter, 'refresh', "effect-list")
        save = self.journal.save
        def slow_retirement(value, **kwargs):
            if value["pending"] is None:
                self.fake.clock.advance(3)
            return save(value, **kwargs)
        for operation in (lambda: dispatch_call(self.adapter, "apply_colours", self.frame()),
                          lambda: dispatch_call(self.adapter, "play_effect", "wled:1", PlaySettings())):
            with self.subTest(operation=operation), patch.object(self.journal, "save", side_effect=slow_retirement), self.assertLogs(
                    "service.adapters.wled", level="WARNING"):
                accepted = operation()
            self.assertEqual((accepted.outcome, accepted.error, accepted.cancelled, accepted.frame),
                             ("accepted", "deadline-exceeded", True, None))
            self.assertIsNone(self.adapter.read_frame()["frame"])
            self.assertIsNone(self.adapter.snapshot().quarantine)
            self.assertEqual(self.adapter.dispatch_status().outcome, "accepted")
            self.assertTrue(self.adapter.recovery_status()["storage_failed"])

    def test_uncertain_write_stays_ambiguous_when_bookkeeping_save_fails_then_recovers(self):
        self.uncertain()
        with patch.object(self.journal, "save", side_effect=OSError()):
            self.assertRefused("deadline-exceeded", self.adapter._save_recovery)
        self.assertTrue(self.adapter.observe().ambiguous)
        self.assertTrue(self.adapter.recovery_status()["storage_failed"])
        self.finish_relaxation()
        self.assertFalse(self.adapter.recovery_status()["storage_failed"])
        self.assertFalse(self.adapter.observe().ambiguous)

    def test_timed_out_read_aborts_at_deadline_and_does_not_drain_write_lane(self):
        attempts = []
        def pending_read(method, path, body=None, *, deadline, is_current):
            self.assertEqual(method, "GET")
            attempt = ControlledAttempt(self.fake.clock, deadline)
            attempts.append(attempt)
            self.fake.clock.advance(max(0, deadline-self.fake.clock().mono))
            raise WledPending(attempt)
        with patch.object(self.adapter.transport, "_request", side_effect=pending_read):
            fixture_call(self.adapter, 'refresh', "health", force=True)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0].aborts, 1)
        self.assertIsNone(self.adapter.transport._draining)
        self.assertNotIn(None, self.adapter.transport._recoveries)
        fixture_call(self.adapter, 'refresh', "health", force=True)
        fixture_call(self.adapter, 'set_power', False)
        self.assertFalse(self.fake.state["on"])
        self.assertLess(self.fake.clock().mono, attempts[0].drain_until)

    def test_firmware_busy_read_skips_observation_without_ending_run(self):
        fixture_call(self.adapter, 'apply_colours', self.frame())
        before = (self.adapter.observe(), self.adapter.read_frame(), self.adapter._state_at)
        response = (b'HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json\r\n'
                    b'Retry-After: 1\r\nContent-Length: 11\r\n\r\n{"error":3}')
        binding = WledHttpBinding(mono=lambda: self.fake.clock().mono)
        with patch.object(self.adapter.transport, "_request", binding), patch(
                "service.adapters.wled_io.socket.socket", return_value=SocketStub(response)):
            fixture_call(self.adapter, 'refresh', "health", force=True)
        self.assertEqual((self.adapter.observe(), self.adapter.read_frame(), self.adapter._state_at), before)
        self.assertTrue(self.adapter._poll_required)
        self.assertEqual(self.adapter.transport._retry_at, self.fake.clock().mono+1)
        self.fake.clock.advance(1)
        fixture_call(self.adapter, 'refresh', "health")
        self.assertFalse(self.adapter._poll_required)
        fixture_call(self.adapter, 'apply_colours', self.frame())

    def test_ownership_guard_revalidated_after_durable_mark_before_handoff(self):
        save = self.journal.save
        def guard_lost(*args, **kwargs):
            result = save(*args, **kwargs)
            self.adapter._obs = replace(self.adapter.observe(), guard_known=False)
            return result
        with patch.object(self.journal, "save", side_effect=guard_lost):
            self.assertRefused("sync-unknown", lambda: fixture_call(self.adapter, 'apply_colours', self.frame()))
        self.assertFalse(any(r[1] == "POST" for r in self.fake.requests))
        self.assertEqual(self.adapter.dispatch_status().outcome, "not-sent")

    def test_spacing_is_charged_at_handoff_after_variable_durable_latency(self):
        save, delays = self.journal.save, [.75]
        def delayed(value, **kwargs):
            if value["pending"] is not None and delays:
                self.fake.clock.advance(delays.pop())
            return save(value, **kwargs)
        with patch.object(self.journal, "save", side_effect=delayed):
            fixture_call(self.adapter, 'apply_colours', self.frame())
            fixture_call(self.adapter, 'apply_colours', self.frame())
        writes = [r for r in self.fake.requests if r[1] == "POST"]
        self.assertGreaterEqual(writes[-1][0]-writes[-2][0], 1)
        self.assertTrue(all(b[0]-a[0] >= .5 for a, b in zip(self.fake.requests, self.fake.requests[1:])))

    def test_suspected_late_write_recovers_after_doubled_window_without_sending_a_look(self):
        self.monitor()
        fixture_call(self.adapter, 'set_power', False)
        before = len([r for r in self.fake.requests if r[1] == "POST"])
        # This matches the old command, contradicts current off, and does not
        # claim whether a person or the old request actually caused it.
        old_epoch = self.adapter.recovery_status()["epoch"]
        pending = self.suspect()
        self.assertGreater(pending.epoch, old_epoch)
        self.assertTrue(self.adapter.recovery_status()["suspected_late_write"])
        self.assertTrue(self.adapter.observe().ambiguous)
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertEqual(len([r for r in self.fake.requests if r[1] == "POST"]), before)
        started = self.fake.clock().mono
        self.fake.clock.advance(5.999)
        self.assertFalse(fixture_call(self.adapter, 'reconcile'))
        self.fake.clock.advance(.001)
        before_reads = len(self.fake.requests)
        self.assertTrue(fixture_call(self.adapter, 'reconcile'))
        self.assertEqual(self.adapter.recovery_status()["k"], 1)
        self.assertEqual(self.adapter.recovery_status()["window"], 6)
        self.assertTrue(all(r[0] >= started+6 for r in self.fake.requests[before_reads:]))
        self.assertEqual(self.adapter.last_end(), "foreign")
        self.assertEqual(len([r for r in self.fake.requests if r[1] == "POST"]), before)
        self.assertIsNone(self.adapter.read_frame()["frame"])
        fixture_call(self.adapter, 'set_power', False)
        self.assertFalse(self.fake.state["on"])

    def test_running_suspicion_ends_foreign_without_look_and_new_start_works_after_clearance(self):
        self.monitor()
        self.adapter.cancel()
        fixture_call(self.adapter, 'apply_colours', self.frame(brightness=30))
        self.assertIsNotNone(self.adapter.read_frame()["frame"])
        before = len([r for r in self.fake.requests if r[1] == "POST"])
        with self.assertLogs("service.adapters.wled", level="WARNING") as log:
            self.suspect()
            self.assertEqual(self.adapter.last_end(), "foreign")
            self.assertIsNone(self.adapter.read_frame()["frame"])
            self.assertEqual(len([r for r in self.fake.requests if r[1] == "POST"]), before)
        self.assertEqual(len(log.output), 1)
        self.assertIn("wled-suspected-late-write light=strip k=1 epoch=", log.output[0])
        self.finish_suspicion()
        self.assertEqual(self.adapter.last_end(), "foreign")
        self.assertRefused("deadline-exceeded", lambda: fixture_call(self.adapter, 'apply_colours', self.frame()))
        self.adapter.cancel()  # explicit new Start
        fixture_call(self.adapter, 'apply_colours', self.frame())
        self.assertEqual(self.adapter.dispatch_status().outcome, "accepted")

    def test_unchanged_clearance_baseline_is_not_a_new_transition(self):
        self.uncertain()  # fake already applied bri=204
        self.finish_relaxation()
        fixture_call(self.adapter, 'set_power', False)
        self.fake.state.update(on=True, bri=204)
        self.fake.state["seg"][0].update(on=True, bri=255)
        # No observed transition since the matching clearance baseline.
        for _ in range(3):
            self.fake.clock.advance(10)
            fixture_call(self.adapter, 'refresh', "health", force=True)
            self.assertFalse(self.adapter.observe().ambiguous)
        self.fake.state["bri"] = 22
        fixture_call(self.adapter, 'refresh', "health", force=True)
        self.suspect()
        self.finish_suspicion()
        epoch = self.adapter.recovery_status()["epoch"]
        # The consumed command cannot fire again, unchanged or after another
        # observed away/back transition that contradicts a later off intent.
        fixture_call(self.adapter, 'set_power', False)
        fixture_call(self.adapter, 'refresh', "health", force=True)
        self.fake.state.update(on=True, bri=204)
        self.fake.state["seg"][0].update(on=True, bri=255)
        for _ in range(3):
            fixture_call(self.adapter, 'refresh', "health", force=True)
            self.assertFalse(self.adapter.observe().ambiguous)
            self.assertEqual(self.adapter.recovery_status()["epoch"], epoch+1)  # only the accepted off mark
        self.assertEqual(self.adapter.recovery_status()["k"], 1)

    def test_suspicion_backoff_and_consumption_persist_with_fresh_monotonic_origin(self):
        self.monitor()
        self.suspect()
        saved = self.journal.load()
        self.restart(wall=1, mono=0)
        self.assertEqual(self.adapter.recovery_status()["k"], 1)
        self.assertEqual(self.adapter.recovery_status()["epoch"], saved["epoch"])
        self.assertEqual(self.adapter.recovery_status()["last_suspicion"], saved["backoff"]["last_wall"])
        self.assertTrue(self.adapter.observe().ambiguous)
        self.assertEqual(self.adapter.last_end(), "foreign")
        self.fake.clock.advance(5.999)
        self.assertFalse(fixture_call(self.adapter, 'reconcile'))
        self.fake.clock.advance(.001)
        self.assertTrue(fixture_call(self.adapter, 'reconcile'))
        self.assertEqual(self.adapter.last_end(), "foreign")
        self.assertEqual(self.journal.load()["monitor"], [])
        fixture_call(self.adapter, 'set_power', False)
        self.fake.state.update(on=True, bri=204)
        self.fake.state["seg"][0].update(on=True, bri=255)
        fixture_call(self.adapter, 'refresh', "health", force=True)
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertEqual(self.adapter.recovery_status()["k"], 1)

    def test_repeated_suspicions_double_windows_saturate_and_keep_journal_bounded(self):
        for k in range(1, 36):
            with self.subTest(k=k):
                self.monitor()
                self.suspect()
                status = self.adapter.recovery_status()
                self.assertEqual(status["k"], k)
                self.assertEqual(status["window"], min(3 * 2**k, 600))
                started = self.fake.clock().mono
                self.assertAlmostEqual(self.adapter._suspicion_until, started+status["window"])
                self.fake.clock.advance(status["window"]-.001)
                self.assertFalse(fixture_call(self.adapter, 'reconcile'))
                before = len(self.fake.requests)
                self.finish_suspicion()
                self.assertTrue(all(r[0] >= started+status["window"] for r in self.fake.requests[before:]))
                saved = self.journal.load()
                self.assertLessEqual(len(saved["monitor"]), 32)
                self.assertEqual(len(saved["incidents"]), min(k, 32))
                self.assertLessEqual(self.path.stat().st_size, 131072)
        self.assertEqual(saved["incidents"][0]["k"], 4)

    def test_backoff_never_shortens_a_base_window_above_600_seconds(self):
        self.monitor()
        self.adapter.transport.relaxation_seconds = 900  # exercise A9's lower bound independently of WLED's S
        self.suspect()
        self.assertEqual(self.adapter.recovery_status()["window"], 900)
        self.fake.clock.advance(899.999)
        self.assertFalse(fixture_call(self.adapter, 'reconcile'))
        self.finish_suspicion()

    def test_backoff_resets_after_24_hours_of_monotonic_quiet_and_persists_reset(self):
        self.monitor()
        self.suspect()
        self.finish_suspicion()
        self.fake.clock.wall += 86400  # a wall jump cannot reset k
        fixture_call(self.adapter, 'refresh', "health", force=True)
        self.assertEqual(self.adapter.recovery_status()["k"], 1)
        self.fake.clock.advance(86400)
        fixture_call(self.adapter, 'refresh', "health", force=True)
        self.assertEqual(self.adapter.recovery_status()["k"], 0)
        self.assertEqual(self.journal.load()["backoff"], dict(k=0, last_wall=None, epoch=None))
        self.monitor()
        self.suspect()
        self.assertEqual(self.adapter.recovery_status()["k"], 1)

    def test_sub_24_hour_quiet_keeps_backoff_and_next_suspicion_increments_it(self):
        self.monitor()
        self.suspect()
        first = self.fake.clock().mono
        self.finish_suspicion()
        self.fake.clock.advance(first+7200-self.fake.clock().mono)
        fixture_call(self.adapter, 'refresh', "health", force=True)
        self.assertEqual(self.adapter.recovery_status()["k"], 1)  # a 1 h reset is too early
        # Establish a fresh signature near the boundary; monitors last 10 min.
        self.fake.clock.advance(first+86300-self.fake.clock().mono)
        self.monitor()
        self.fake.clock.advance(first+86399.999-self.fake.clock().mono)
        self.suspect()
        self.assertLess(self.fake.clock().mono-first, 86400)
        self.assertEqual(self.adapter.recovery_status()["k"], 2)
        self.assertEqual(self.adapter.recovery_status()["window"], 12)
        self.assertEqual(self.journal.load()["backoff"]["k"], 2)

    def test_second_suspicion_during_running_window_supersedes_epoch_and_restarts_window(self):
        self.monitor(80)
        self.monitor(60)
        older = self.suspect(204)
        first_until = self.adapter._suspicion_until
        self.fake.clock.advance(1)
        newer = self.suspect(153)
        self.assertGreater(newer.epoch, older.epoch)
        self.assertEqual(self.adapter.recovery_status()["k"], 2)
        self.assertEqual(self.adapter.recovery_status()["window"], 12)
        before = len(self.fake.requests)
        self.assertFalse(fixture_call(self.adapter, 'reconcile', epoch=older.epoch))
        self.assertEqual(len(self.fake.requests), before)
        self.fake.clock.advance(max(0, first_until-self.fake.clock().mono))
        self.assertFalse(fixture_call(self.adapter, 'reconcile'))
        self.assertEqual(self.adapter.quarantine_status().epoch, newer.epoch)
        self.finish_suspicion()

    def test_health_observations_continue_during_a_long_suspicion_window(self):
        self.monitor(80)
        self.monitor(60)
        self.adapter.transport.relaxation_seconds = 20
        older = self.suspect(204)
        self.fake.state["bri"] = 153
        self.fake.clock.advance(10)
        with self.assertLogs("service.adapters.wled", level="WARNING"):
            fixture_call(self.adapter, 'refresh', "health")
        self.assertGreater(self.adapter.quarantine_status().epoch, older.epoch)
        self.assertEqual(self.adapter.recovery_status()["k"], 2)
        self.assertEqual(self.adapter.recovery_status()["window"], 80)
        self.finish_suspicion()

    def test_clearance_racing_newer_suspicion_never_clears_the_new_epoch(self):
        self.monitor(80)
        self.monitor(60)
        older = self.suspect(204)
        self.fake.clock.advance(6)
        save, fired = self.journal.save, []
        def race(value, **kwargs):
            result = save(value, **kwargs)
            if value["pending"] is None and not fired:
                fired.append(True)
                self.fake.state["bri"] = 153
                with self.adapter._snapshot_lock:
                    self.assertTrue(self.adapter._commit_snapshot(
                        deepcopy(self.fake.info), deepcopy(self.fake.state), self.fake.clock()))
                self.adapter._save_recovery()
            return result
        with patch.object(self.journal, "save", side_effect=race), self.assertLogs(
                "service.adapters.wled", level="WARNING"):
            self.assertFalse(fixture_call(self.adapter, 'reconcile', epoch=older.epoch))
        newer = self.adapter.quarantine_status()
        self.assertGreater(newer.epoch, older.epoch)
        self.assertTrue(self.adapter.observe().ambiguous)
        self.assertEqual(self.journal.load()["pending"]["epoch"], newer.epoch)
        self.assertEqual(self.journal.load()["backoff"]["k"], 2)
        self.finish_suspicion()

    def test_suspicion_retains_actual_unresolved_work_in_superseding_epoch(self):
        self.monitor(80)
        self.adapter.cancel()
        self.binding.pending = True
        self.assertRefused("ambiguous-command", lambda: fixture_call(self.adapter, 'apply_colours', self.frame(brightness=60)))
        outstanding = self.adapter.quarantine_status()
        commands = deepcopy(self.journal.load()["commands"])
        attempt = self.binding.last_attempt
        self.fake.clock.advance(attempt.drain_until-self.fake.clock().mono)
        self.assertFalse(fixture_call(self.adapter, 'reconcile'))  # abort the actual in-flight work first
        newer = self.suspect(204)
        self.assertGreater(newer.epoch, outstanding.epoch)
        self.assertEqual(newer.writes, outstanding.writes)
        self.assertEqual(self.journal.load()["commands"], commands)
        self.finish_suspicion()
        self.assertEqual([c["write"] for m in self.journal.load()["monitor"] for c in m["commands"]],
                         list(outstanding.writes))

    def test_accepted_preparation_component_is_excluded_from_late_write_monitors(self):
        self.fake.state["on"] = False
        fixture_call(self.adapter, 'refresh', "health", force=True)
        posts = []
        def second_pending(method, path, body):
            if method == "POST":
                posts.append(True)
                self.binding.pending = len(posts) == 2
        self.fake.hook = second_pending
        self.assertRefused("ambiguous-command", lambda: fixture_call(self.adapter, 'apply_colours', self.frame()))
        pending = self.adapter.quarantine_status()
        self.assertEqual(pending.components, ("accepted", "uncertain"))
        self.fake.state["bri"] = 22
        self.finish_relaxation()
        commands = [c["write"] for m in self.journal.load()["monitor"] for c in m["commands"]]
        self.assertEqual(commands, [pending.writes[1]])

    def test_legacy_recovery_record_upgrades_into_finite_suspicion_window(self):
        self.uncertain()
        saved = self.journal.load()
        saved.pop("backoff")
        saved.pop("incidents")
        saved.update(version=1, disabled=True)
        self.journal.save(saved)
        self.restart()
        self.assertEqual(self.adapter.recovery_status()["k"], 1)
        self.assertTrue(self.adapter.observe().ambiguous)
        self.fake.clock.advance(5.999)
        self.assertFalse(fixture_call(self.adapter, 'reconcile'))
        self.fake.clock.advance(.001)
        self.assertTrue(fixture_call(self.adapter, 'reconcile'))
        self.assertEqual(self.journal.load()["version"], 2)
        self.assertNotIn("disabled", self.journal.load())
        fixture_call(self.adapter, 'set_power', False)

    def test_pixels_are_unobservable_and_never_fabricate_receipt_or_late_write_match(self):
        fixture_call(self.adapter, 'apply_colours', self.frame())
        self.uncertain()  # steady i-only frame
        self.assertEqual(self.journal.load()["commands"][0]["controls"], {"seg": [{"id": 0}]})
        self.finish_relaxation()
        self.fake.pixels[0] = (1, 2, 3)
        self.fake.clock.advance(10)
        fixture_call(self.adapter, 'refresh', "health")
        self.assertFalse(self.adapter.recovery_status()["suspected_late_write"])
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_diagnostic_window_expires_without_extending_execution_lifetime_claim(self):
        self.uncertain()
        self.fake.state["bri"] = 22
        self.finish_relaxation()
        self.fake.clock.advance(600.001)
        self.fake.state["bri"] = 204
        fixture_call(self.adapter, 'refresh', "health")
        self.assertFalse(self.adapter.recovery_status()["suspected_late_write"])

    def test_unknown_profile_and_untrusted_or_missing_journal_fail_closed(self):
        self.assertRefused("unsupported", lambda: WledAdapter(AdapterConfig("strip", "wled"),
            transport=WledTransport(WledHttpBinding())))
        saved = self.journal.load()
        self.journal.save(dict(saved, binding="0" * 64))
        self.assertRefused("ambiguous-command", self.make_adapter)
        missing = self.path.with_name("missing.json")
        self.assertRefused("ambiguous-command", lambda: RecoveryJournal(missing))

    def test_numeric_peer_retargeting_cannot_reuse_old_recovery_binding(self):
        self.binding.port = 81
        self.assertRefused("ambiguous-command", self.make_adapter)

    def test_journal_permissions_symlinks_lock_and_atomic_write_order(self):
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertRefused("ambiguous-command", lambda: RecoveryJournal(self.path))
        symlink = self.path.with_name("alias.json")
        symlink.symlink_to(self.path)
        self.assertRefused("ambiguous-command", lambda: RecoveryJournal(symlink))
        events = []
        fsync, replace_file = os.fsync, os.replace
        def sync(fd):
            events.append("fsync")
            return fsync(fd)
        def replace_path(*args):
            events.append("replace")
            return replace_file(*args)
        with patch("service.adapters.wled_io.os.fsync", side_effect=sync), patch(
                "service.adapters.wled_io.os.replace", side_effect=replace_path):
            self.journal.save(self.journal.load())
        self.assertEqual(events, ["fsync", "replace", "fsync"])


class SocketStub:
    def __init__(self, response=None, *, block_at_eof=False, release_on_shutdown=True):
        self.response = response
        self.block_at_eof = block_at_eof
        self.release_on_shutdown = release_on_shutdown
        self.released = threading.Event()
        self.receiving = threading.Event()
        self.options = []
        self.sent = []
        self.connected = []
        self.closed = False
        self.events = []
        self.shutdown_threads = []
        self.close_threads = []

    def setsockopt(self, level, option, value):
        self.options.append((level, option, value))
        self.events.append("linger-set")

    def getsockopt(self, *args):
        self.events.append("linger-verified")
        return self.options[-1][2]

    def settimeout(self, value):
        pass

    def connect(self, address):
        self.events.append("connect")
        self.connected.append(address)

    def sendall(self, value):
        self.sent.append(value)

    def recv(self, size):
        if self.response is None or self.block_at_eof and not self.response:
            self.receiving.set()
            if not self.released.wait(5):
                raise AssertionError("barrier timed out")
            return b""
        value, self.response = self.response[:size], self.response[size:]
        return value

    def shutdown(self, how):
        self.events.append(("shutdown", how))
        self.shutdown_threads.append(threading.current_thread())
        if self.release_on_shutdown:
            self.released.set()

    def close(self):
        self.events.append("close")
        self.close_threads.append(threading.current_thread())
        self.closed = True

    def fileno(self):
        return -1 if self.closed else 51


class DirectHttpTests(ErrorAssertions, unittest.TestCase):
    def test_binding_cfg_guard_refuses_without_constructing_any_http_attempt(self):
        from service.adapters.wled import WledNotSent
        binding = WledHttpBinding()
        with patch("service.adapters.wled_io._HttpAttempt") as attempt:
            for method in ("GET", "POST"):
                with self.subTest(method=method):
                    body = {"on": False, "seg": [{"id": 0, "on": False}]} if method == "POST" else None
                    with self.assertRaises(WledNotSent):
                        binding(method, "/json/cfg", body, deadline=time.monotonic()+3, is_current=lambda: True)
            attempt.assert_not_called()

    def test_validated_reply_disables_linger_only_after_complete_body_and_before_close(self):
        for method, status, body in (("GET", 200, b'{}'), ("POST", 200, b'{"success":true}'),
                                     ("POST", 400, b'{"error":9}'), ("POST", 503, b'{"error":3}')):
            with self.subTest(method=method, status=status):
                response = b'HTTP/1.1 %d Reply\r\nContent-Length: %d\r\n\r\n' % (status, len(body)) + body
                sock = SocketStub(response)
                recv, option = sock.recv, sock.setsockopt
                sock.recv = lambda size: recv(min(size, 1))
                def set_option(level, name, value):
                    if struct.unpack("ii", value) == (0, 0):
                        self.assertEqual(sock.response, b"", "read the declared body before disabling linger")
                    option(level, name, value)
                sock.setsockopt = set_option
                binding = WledHttpBinding()
                with patch("service.adapters.wled_io.socket.socket", return_value=sock):
                    request = {"on": False, "seg": [{"id": 0, "on": False}]} if method == "POST" else None
                    self.assertEqual(binding(method, "/json/state", request,
                        deadline=time.monotonic()+3, is_current=lambda: True), body)
                self.assertEqual([struct.unpack("ii", value) for _, _, value in sock.options], [(1, 0), (0, 0)])
                self.assertEqual(sock.events[-2:], ["linger-set", "close"])
                self.assertEqual(sock.shutdown_threads, [])
                self.assertEqual(sock.close_threads, [binding.last_attempt._thread])
                self.assertTrue(binding.last_attempt.reply_validated)
                self.assertFalse(binding.last_attempt.closure_verified)
                self.assertEqual(sock.fileno(), -1)

    def test_uncertain_or_malformed_reply_keeps_abortive_close(self):
        for body in (b'{"success":false}', b'{}', b'{"success":true,"extra":1}',
                     b'{"success":true,"success":true}', b'{"success":NaN}', b'{'):
            with self.subTest(body=body):
                response = b'HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n' % len(body) + body
                sock = SocketStub(response)
                binding = WledHttpBinding()
                with patch("service.adapters.wled_io.socket.socket", return_value=sock):
                    try:
                        binding("POST", "/json/state", {"on": False, "seg": [{"id": 0, "on": False}]},
                                deadline=time.monotonic()+3, is_current=lambda: True)
                    except (ValueError, AdapterError):
                        pass
                self.assertFalse(binding.last_attempt.reply_validated)
                self.assertTrue(binding.last_attempt.closure_verified)
                self.assertEqual([struct.unpack("ii", value) for _, _, value in sock.options], [(1, 0)])
                self.assertEqual(sock.events[-2:], [("shutdown", socket.SHUT_RD), "close"])

    def test_missing_map_reads_body_before_graceful_close_and_bad_framing_keeps_reset(self):
        for malformed in (False, True):
            with self.subTest(malformed=malformed):
                sock = SocketStub(MISSING_MAP_RESPONSE[:-1] if malformed else MISSING_MAP_RESPONSE)
                recv = sock.recv
                sock.recv = lambda size: recv(min(size, 1))
                binding = WledHttpBinding()
                with patch("service.adapters.wled_io.socket.socket", return_value=sock):
                    with self.assertRaises(ValueError if malformed else WledMissingMap):
                        binding("GET", "/ledmap.json", deadline=time.monotonic()+3, is_current=lambda: True)
                self.assertEqual(sock.response, b"")
                self.assertEqual(binding.last_attempt.reply_validated, not malformed)
                self.assertEqual(binding.last_attempt.closure_verified, malformed)
                self.assertEqual([struct.unpack("ii", value) for _, _, value in sock.options],
                                 [(1, 0)] if malformed else [(1, 0), (0, 0)])

    def test_send_failure_keeps_abortive_close(self):
        sock = SocketStub()
        binding = WledHttpBinding()
        with patch("service.adapters.wled_io.socket.socket", return_value=sock), patch.object(
                sock, "sendall", side_effect=OSError("synthetic partial send failure")):
            with self.assertRaises(OSError):
                binding("POST", "/json/state", {"on": False, "seg": [{"id": 0, "on": False}]},
                        deadline=time.monotonic()+3, is_current=lambda: True)
        self.assertFalse(binding.last_attempt.reply_validated)
        self.assertTrue(binding.last_attempt.closure_verified)
        self.assertEqual([struct.unpack("ii", value) for _, _, value in sock.options], [(1, 0)])

    def test_failed_linger_disable_keeps_reset_without_discarding_accepted_reply(self):
        sock = SocketStub(b'HTTP/1.1 200 OK\r\nContent-Length: 16\r\n\r\n{"success":true}')
        option = sock.setsockopt
        def fail_disable(level, name, value):
            if struct.unpack("ii", value) == (0, 0):
                raise OSError("synthetic linger failure")
            option(level, name, value)
        sock.setsockopt = fail_disable
        binding = WledHttpBinding()
        with patch("service.adapters.wled_io.socket.socket", return_value=sock):
            self.assertEqual(binding("POST", "/json/state", {"seg": [{"id": 0, "on": False}]},
                deadline=time.monotonic()+3, is_current=lambda: True), b'{"success":true}')
        self.assertTrue(binding.last_attempt.reply_validated)
        self.assertTrue(binding.last_attempt.closure_verified)
        self.assertEqual(sock.events[-2:], [("shutdown", socket.SHUT_RD), "close"])
        self.assertEqual(sock.fileno(), -1)

    def test_abort_after_validation_still_closes_abortively(self):
        body = b'{"success":true}'
        sock = SocketStub(b'HTTP/1.1 200 OK\r\nContent-Length: 16\r\n\r\n' + body)
        closing, release = threading.Event(), threading.Event()
        close = _HttpAttempt._close
        errors = []
        def held_close(attempt):
            if attempt.reply_validated:
                closing.set()
                if not release.wait(5):
                    errors.append("close barrier timed out")
            return close(attempt)
        with patch("service.adapters.wled_io.socket.socket", return_value=sock), patch.object(
                _HttpAttempt, "_close", held_close):
            attempt = _HttpAttempt(WledHttpBinding(), "POST", "/json/state", {"seg": [{"id": 0, "on": False}]},
                                   time.monotonic()+3, lambda: True)
            aborter = threading.Thread(target=attempt.abort)
            try:
                self.assertTrue(closing.wait(5))
                aborter.start()
                self.assertTrue(sock.released.wait(5))  # abort owns the decision before close
                release.set()
                aborter.join(5)
                attempt._thread.join(5)
            finally:
                release.set()
                attempt.abort()
                if aborter.ident is not None:
                    aborter.join(5)
                attempt._thread.join(5)
        self.assertFalse(aborter.is_alive() or attempt._thread.is_alive())
        self.assertEqual(errors, [])
        with self.assertRaises(TimeoutError):
            attempt.result()
        self.assertTrue(attempt.closure_verified)
        self.assertEqual([struct.unpack("ii", value) for _, _, value in sock.options], [(1, 0)])

    def test_gzip_missing_map_404_precedes_encoding_check_on_exact_read_paths(self):
        import gzip
        self.assertEqual(gzip.decompress(MISSING_MAP_PAGE),
                         b"<!DOCTYPE html><html><body>404 Not Found</body></html>")
        self.assertIn(b"Content-Encoding: gzip\r\n", MISSING_MAP_RESPONSE)
        self.assertIn(b"Content-Length: %d\r\n" % len(MISSING_MAP_PAGE), MISSING_MAP_RESPONSE)
        for path in ("/ledmap.json", "/ledmap1.json", "/ledmap999.json"):
            with self.subTest(path=path):
                clock = ManualClock()
                binding = WledHttpBinding(mono=lambda: clock().mono)
                sock = SocketStub(MISSING_MAP_RESPONSE)
                with patch("service.adapters.wled_io.socket.socket", return_value=sock):
                    error_type = None
                    try:
                        binding("GET", path, deadline=3, is_current=lambda: True)
                    except Exception as error:
                        error_type = type(error)
                    self.assertIs(error_type, WledMissingMap)
                self.assertTrue(sock.closed)
                self.assertEqual(len(sock.sent), 1)
        # A gzip 200 map is not equivalent to absence, nor is another 404.
        for path, response in (("/ledmap.json", MISSING_MAP_RESPONSE.replace(b"404 Not Found", b"200 OK")),
                               ("/json/si", MISSING_MAP_RESPONSE)):
            sock = SocketStub(response)
            with patch("service.adapters.wled_io.socket.socket", return_value=sock):
                with self.assertRaises(ValueError):
                    WledHttpBinding()("GET", path, deadline=time.monotonic()+3, is_current=lambda: True)

    def test_fake_missing_map_uses_firmware_http_answer_and_production_parser(self):
        fake = WledFake()
        original = _HttpAttempt._response
        calls = []
        def checked(attempt, sock):
            calls.append((attempt.method, attempt.path))
            return original(attempt, sock)
        with patch.object(_HttpAttempt, "_response", checked):
            adapter = fake.adapter()
            fixture_call(adapter, 'refresh', "layout")
        self.assertEqual(calls, [("GET", "/ledmap.json")])
        self.assertEqual(adapter.read_layout().status, "ready")

    def test_reads_have_no_uncertain_write_drain_allowance(self):
        response = b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}'
        clock = ManualClock()
        binding = WledHttpBinding(mono=lambda: clock().mono)
        with patch("service.adapters.wled_io.socket.socket", return_value=SocketStub(response)):
            binding("GET", "/json/si", deadline=3, is_current=lambda: True)
        self.assertEqual(binding.last_attempt.drain_until, 3)

    def test_failed_attempt_construction_does_not_reuse_previous_attempt(self):
        from service.adapters.wled import WledNotSent
        binding = WledHttpBinding()
        binding.last_attempt = object()
        with patch("service.adapters.wled_io._HttpAttempt", side_effect=RuntimeError()):
            error_type = None
            try:
                binding("POST", "/json/state", {"on": False, "seg": [{"id": 0, "on": False}]},
                        deadline=time.monotonic()+3, is_current=lambda: True)
            except Exception as error:
                error_type = type(error)
            self.assertIs(error_type, WledNotSent)
        self.assertIsNone(binding.last_attempt)

    def test_ipv6_host_header_is_bracketed(self):
        response = b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}'
        sock = SocketStub(response)
        with patch("service.adapters.wled_io.socket.socket", return_value=sock):
            WledHttpBinding("::1")("GET", "/json/si", deadline=time.monotonic()+3, is_current=lambda: True)
        self.assertIn(b"Host: [::1]\r\n", sock.sent[0])

    def test_unverified_socket_linger_refuses_before_connect_or_transmission(self):
        from service.adapters.wled import WledNotSent
        clock = ManualClock()
        binding = WledHttpBinding(mono=lambda: clock().mono)
        sock = SocketStub(b'HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n')
        sock.getsockopt = lambda *args: struct.pack("ii", 0, 0)
        with patch("service.adapters.wled_io.socket.socket", return_value=sock):
            with self.assertRaises(WledNotSent):
                binding("GET", "/json/si", deadline=3, is_current=lambda: True)
        self.assertEqual(sock.connected, [])
        self.assertEqual(sock.sent, [])
        self.assertTrue(sock.closed)

    def test_loopback_socket_linger_roundtrip_and_abortive_peer_reset(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
        except PermissionError:
            listener.close()
            self.skipTest("loopback bind unavailable in this sandbox")
        try:
            for mode, method, path, body in (("normal", "GET", "/json/si", b'{}'),
                    ("normal", "POST", "/json/state", b'{"success":true}'),
                    ("missing-map", "GET", "/ledmap.json", None),
                    ("uncertain", "POST", "/json/state", b'{"success":false}'),
                    ("malformed", "POST", "/json/state", b'{'),
                    ("abort", "POST", "/json/state", None)):
                with self.subTest(mode=mode, method=method):
                    entered, observed = threading.Event(), threading.Event()
                    errors, closure = [], []
                    def serve():
                        try:
                            listener.settimeout(5)
                            connection, _ = listener.accept()
                            with connection:
                                connection.settimeout(5)
                                request = bytearray()
                                while b"\r\n\r\n" not in request:
                                    chunk = connection.recv(4096)
                                    if not chunk:
                                        raise ValueError("incomplete request")
                                    request.extend(chunk)
                                head, request_body = bytes(request).split(b"\r\n\r\n", 1)
                                size = next(int(line.split(b":", 1)[1]) for line in head.split(b"\r\n")
                                            if line.startswith(b"Content-Length:"))
                                while len(request_body) < size:
                                    chunk = connection.recv(size-len(request_body))
                                    if not chunk:
                                        raise ValueError("incomplete request body")
                                    request_body += chunk
                                entered.set()
                                if mode != "abort":
                                    reply = (MISSING_MAP_RESPONSE if mode == "missing-map" else
                                        b'HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n' % len(body) + body)
                                    headers, payload = reply.split(b"\r\n\r\n", 1)
                                    connection.sendall(headers+b"\r\n\r\n")
                                    connection.sendall(payload)
                                try:
                                    closure.append("eof" if connection.recv(1) == b"" else "unexpected-data")
                                except ConnectionResetError:
                                    closure.append("reset")
                                observed.set()
                        except Exception:
                            errors.append("loopback-server")
                            observed.set()
                    server = threading.Thread(target=serve)
                    server.start()
                    binding = WledHttpBinding(port=listener.getsockname()[1])
                    deadline = time.monotonic()+3
                    request = {"on": False, "seg": [{"id": 0, "on": False}]} if method == "POST" else None
                    attempt = _HttpAttempt(binding, method, path, request, deadline, lambda: True)
                    try:
                        self.assertTrue(entered.wait(5))
                        if mode == "abort":
                            attempt.abort()
                            with self.assertRaises(TimeoutError):
                                attempt.result()
                        elif mode in ("missing-map", "malformed"):
                            with self.assertRaises(WledMissingMap if mode == "missing-map" else ValueError):
                                attempt.wait(deadline)
                        else:
                            self.assertEqual(attempt.wait(deadline), body)
                        self.assertTrue(observed.wait(5))
                        graceful = mode in ("normal", "missing-map")
                        self.assertEqual(errors, [])
                        self.assertEqual(closure, ["eof" if graceful else "reset"])
                        self.assertTrue(attempt.linger_verified)
                        self.assertEqual(attempt.closure_verified, not graceful)
                    finally:
                        attempt.abort()
                        server.join(5)
                        attempt._thread.join(5)
                    self.assertFalse(server.is_alive() or attempt._thread.is_alive())
        finally:
            listener.close()

    def test_socket_linger_verified_at_open_abort_closes_descriptor_no_wrappers_or_reuse(self):
        for response in (None, b'HTTP/1.1 200 OK\r\n',
                         b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{'):
            with self.subTest(response=response):
                clock = ManualClock()
                binding = WledHttpBinding(mono=lambda: clock().mono)
                sock = SocketStub(response, block_at_eof=True)
                with patch("service.adapters.wled_io.socket.socket", return_value=sock) as factory:
                    attempt = _HttpAttempt(binding, "POST", "/json/state", {"on": False, "seg": [{"id": 0, "on": False}]},
                                           3, lambda: True)
                    try:
                        self.assertTrue(sock.receiving.wait(5))
                        with self.assertRaises(WledPending):
                            attempt.wait(0)
                        self.assertFalse(sock.closed)
                        self.assertEqual(attempt.drain_until, 33)
                        self.assertEqual(sock.events[:3], ["linger-set", "linger-verified", "connect"])
                        self.assertEqual(sock.options, [(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))])
                        clock.advance(33)
                        attempt.abort()
                        self.assertTrue(attempt.closure_verified)
                        self.assertFalse(attempt.abort_fallback_close)
                        self.assertEqual(sock.fileno(), -1)
                        self.assertEqual(attempt.closed_at, 33)
                        self.assertEqual(factory.call_count, 1)
                        self.assertEqual(sock.connected, [("127.0.0.1", 80)])
                        self.assertEqual(sock.events[-2:], [("shutdown", socket.SHUT_RD), "close"])
                        self.assertEqual(sock.shutdown_threads, [threading.current_thread()])
                        self.assertEqual(sock.close_threads, [attempt._thread])
                        attempt._thread.join(5)
                        self.assertFalse(attempt._thread.is_alive())
                        attempt.abort()
                        self.assertEqual(sock.events.count(("shutdown", socket.SHUT_RD)), 1)
                        self.assertEqual(sock.events.count("close"), 1)
                        with self.assertRaises(TimeoutError):
                            attempt.result()
                    finally:
                        attempt.abort()
                        sock.released.set()
                        attempt._thread.join(5)

    def test_abort_before_recv_keeps_fd_until_request_thread_close_and_then_verifies(self):
        sock = SocketStub()
        at_recv, allow_recv = threading.Event(), threading.Event()
        waiting, allow_wait = threading.Event(), threading.Event()
        at_close, allow_close = threading.Event(), threading.Event()
        errors, evidence = [], []
        recv, close = sock.recv, sock.close

        def delayed_recv(size):
            at_recv.set()
            if not allow_recv.wait(5):
                errors.append("recv barrier timed out")
            return recv(size)

        def delayed_close():
            at_close.set()
            if not allow_close.wait(5):
                errors.append("close barrier timed out")
            close()

        sock.recv, sock.close = delayed_recv, delayed_close
        with patch("service.adapters.wled_io.socket.socket", return_value=sock):
            attempt = _HttpAttempt(WledHttpBinding(), "GET", "/json/si", None,
                                   time.monotonic()+3, lambda: True)
            wait = attempt._done.wait

            def bounded_wait(timeout):
                self.assertEqual(timeout, 1)
                waiting.set()
                if not allow_wait.wait(5):
                    errors.append("abort wait barrier timed out")
                return wait(0)

            def abort():
                try:
                    attempt.abort()
                except Exception as error:
                    errors.append(error)

            attempt.add_done_callback(lambda done: evidence.append(
                (done.closure_verified, done.closed_at, sock.fileno(), done.abort_fallback_close)))
            aborter = threading.Thread(target=abort)
            with patch.object(attempt._done, "wait", side_effect=bounded_wait):
                try:
                    self.assertTrue(at_recv.wait(5))
                    aborter.start()
                    self.assertTrue(waiting.wait(5))
                    acquired = attempt._mutex.acquire(blocking=False)
                    if acquired:
                        attempt._mutex.release()
                    self.assertTrue(acquired, "abort wait must release the mutex")
                    self.assertEqual(sock.events[-1], ("shutdown", socket.SHUT_RD))
                    self.assertEqual(sock.fileno(), 51)
                    self.assertFalse(attempt.closure_verified or attempt._done.is_set())
                    allow_recv.set()
                    self.assertTrue(at_close.wait(5))
                    self.assertEqual(sock.fileno(), 51)
                    self.assertFalse(attempt.closure_verified or attempt._done.is_set())
                    self.assertIsNone(attempt.closed_at)
                    allow_close.set()
                    self.assertTrue(wait(5))
                finally:
                    allow_recv.set()
                    allow_close.set()
                    allow_wait.set()
                    if aborter.ident is not None:
                        aborter.join(5)
                    attempt._thread.join(5)
                    attempt.abort()
        self.assertFalse(aborter.is_alive() or attempt._thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(sock.events[-2:], [("shutdown", socket.SHUT_RD), "close"])
        self.assertEqual(sock.shutdown_threads, [aborter])
        self.assertEqual(sock.close_threads, [attempt._thread])
        self.assertEqual(evidence, [(True, attempt.closed_at, -1, False)])
        with self.assertRaises(TimeoutError):
            attempt.result()

    def test_abort_fallback_closes_only_after_bounded_wait_and_records_evidence(self):
        sock = SocketStub(release_on_shutdown=False)
        waiting, expire = threading.Event(), threading.Event()
        errors, evidence = [], []
        with patch("service.adapters.wled_io.socket.socket", return_value=sock):
            attempt = _HttpAttempt(WledHttpBinding(), "GET", "/json/si", None,
                                   time.monotonic()+3, lambda: True)

            def bounded_wait(timeout):
                self.assertEqual(timeout, 1)
                waiting.set()
                if not expire.wait(5):
                    errors.append("fallback wait barrier timed out")
                return False  # Controlled expiry while the request is stuck.

            def abort():
                try:
                    attempt.abort()
                except Exception as error:
                    errors.append(error)

            attempt.add_done_callback(lambda done: evidence.append(
                (done.abort_fallback_close, done.closure_verified, sock.fileno())))
            aborter = threading.Thread(target=abort)
            with patch.object(attempt._done, "wait", side_effect=bounded_wait):
                try:
                    self.assertTrue(sock.receiving.wait(5))
                    aborter.start()
                    self.assertTrue(waiting.wait(5))
                    self.assertFalse(sock.closed or attempt.abort_fallback_close or attempt.closure_verified)
                    self.assertIsNone(attempt.closed_at)
                    expire.set()
                    aborter.join(5)
                    self.assertFalse(aborter.is_alive())
                    self.assertTrue(attempt._thread.is_alive())
                    self.assertEqual(evidence, [(True, True, -1)])
                    self.assertTrue(attempt._done.is_set())
                    attempt.abort()
                finally:
                    expire.set()
                    sock.released.set()
                    if aborter.ident is not None:
                        aborter.join(5)
                    attempt._thread.join(5)
                    attempt.abort()
        self.assertFalse(aborter.is_alive() or attempt._thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(sock.events[-2:], [("shutdown", socket.SHUT_RD), "close"])
        self.assertEqual(sock.shutdown_threads, [aborter])
        self.assertEqual(sock.close_threads, [aborter])
        with self.assertRaises(TimeoutError):
            attempt.result()

    def test_request_thread_abort_closes_directly_without_waiting_on_itself(self):
        sock = SocketStub()
        entered, proceed = threading.Event(), threading.Event()
        errors = []

        def response(attempt, wire):
            entered.set()
            if not proceed.wait(5):
                errors.append("self-abort barrier timed out")
            attempt.abort()
            return b'{"success":true}'  # An aborted request cannot publish it.

        with patch("service.adapters.wled_io.socket.socket", return_value=sock), patch.object(
                _HttpAttempt, "_response", response):
            attempt = _HttpAttempt(WledHttpBinding(), "GET", "/json/si", None,
                                   time.monotonic()+3, lambda: True)
            wait = attempt._done.wait
            with patch.object(attempt._done, "wait", side_effect=AssertionError("self-wait")) as waiter:
                try:
                    self.assertTrue(entered.wait(5))
                    proceed.set()
                    self.assertTrue(wait(5))
                finally:
                    proceed.set()
                    attempt._thread.join(5)
                    attempt.abort()
                waiter.assert_not_called()
        self.assertFalse(attempt._thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(sock.events[-2:], [("shutdown", socket.SHUT_RD), "close"])
        self.assertEqual(sock.shutdown_threads, [attempt._thread])
        self.assertEqual(sock.close_threads, [attempt._thread])
        self.assertTrue(attempt.closure_verified)
        self.assertFalse(attempt.abort_fallback_close)
        self.assertIsNone(attempt._value)
        with self.assertRaises(TimeoutError):
            attempt.result()

    def test_shutdown_error_still_closes_unconnected_socket_without_transmission(self):
        from service.adapters.wled import WledNotSent
        clock = ManualClock()
        binding = WledHttpBinding(mono=lambda: clock().mono)
        sock = SocketStub()
        with patch("service.adapters.wled_io.socket.socket", return_value=sock), patch.object(
                sock, "connect", side_effect=OSError("synthetic connect failure")), patch.object(
                sock, "shutdown", side_effect=OSError("synthetic unconnected socket")) as shutdown:
            with self.assertRaises(WledNotSent):
                binding("GET", "/json/si", deadline=3, is_current=lambda: True)
            binding.last_attempt._thread.join(5)
            self.assertFalse(binding.last_attempt._thread.is_alive())
            shutdown.assert_called_once_with(socket.SHUT_RD)
            self.assertEqual(sock.events.count("close"), 1)
            self.assertTrue(binding.last_attempt.closure_verified)
            self.assertEqual(sock.fileno(), -1)
            self.assertEqual(sock.sent, [])

    def test_http_success_redirect_throttle_and_malformed_bodies_never_retry(self):
        from service.adapters.wled import WledThrottle
        for response, error in ((b'HTTP/1.1 200 OK\r\nContent-Length: 16\r\n\r\n{"success":true}', None),
                (b'HTTP/1.1 302 Found\r\nContent-Length: 0\r\nLocation: /json/cfg\r\n\r\n', ValueError),
                (b'HTTP/1.1 429 Rate\r\nContent-Length: 0\r\nRetry-After: 2\r\n\r\n', WledThrottle),
                (b'HTTP/1.1 200 OK\r\nContent-Length: 0\r\nContent-Length: 1\r\n\r\n', ValueError)):
            with self.subTest(error=error):
                clock = ManualClock()
                binding = WledHttpBinding(mono=lambda: clock().mono)
                sock = SocketStub(response)
                with patch("service.adapters.wled_io.socket.socket", return_value=sock) as factory:
                    if error:
                        with self.assertRaises(error):
                            binding("GET", "/json/si", deadline=3, is_current=lambda: True)
                    else:
                        self.assertEqual(binding("GET", "/json/si", deadline=3, is_current=lambda: True), b'{"success":true}')
                    self.assertEqual(factory.call_count, 1)
                    self.assertTrue(sock.closed)
                    self.assertEqual(sock.events[-2:], [("shutdown", socket.SHUT_RD), "close"] if error
                                     else ["linger-set", "close"])
                    self.assertEqual(sock.close_threads, [binding.last_attempt._thread])
                    self.assertIn(b"Connection: close\r\n", sock.sent[0])


if __name__ == "__main__":
    unittest.main()
