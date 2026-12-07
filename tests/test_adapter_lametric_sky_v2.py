"""Direct SKY v2 receipts, detached recovery accounting and private runtime seam."""

from copy import deepcopy
from dataclasses import asdict, replace
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from service.adapters.base import Adapter, AdapterError, DispatchContext, DispatchResult, PlaySettings, revision
from service.adapters.lametric_sky import build_runtime_adapter
from service.lights import DeviceRef, LightConfig
from test_adapter_lametric_sky import SkyFixture


class InterfaceV2Tests(SkyFixture, unittest.TestCase):
    def context(self, seconds=3, current=lambda: True):
        return DispatchContext(self.clock().mono + seconds, current)

    def uncertain_off(self):
        adapter = self.ready()
        self.fake.fault, self.fake.fault_operation = "malformed", "write-display"
        result = adapter.set_power(False, context=self.context())
        self.assertEqual((result.outcome, result.error, result.cancelled, result.components),
                         ("uncertain", "ambiguous-command", True, ("uncertain",)))
        self.fake.fault = None
        return adapter, adapter.snapshot().quarantine

    def uncertain_write_with_observation(self, *, known, external, word):
        adapter = self.ready()
        self.fake.fault, self.fake.fault_operation = "malformed", "write-display"
        run = self.fake.run
        def observe_during_write(exchange, method, path, *args):
            reply = run(exchange, method, path, *args)
            if method == "PUT":
                # The device applied the write, but its acknowledgement is
                # malformed. Publish guard/ownership evidence before settlement.
                with adapter._lock:
                    adapter._obs = replace(adapter._obs, guard_known=known)
                adapter._check_ownership(dict(adapter._stream,
                    status="receiving" if external else "stopped"), None)
            return reply
        self.fake.run = observe_during_write
        before = list(self.fake.commands)
        result = adapter.set_power(False, context=self.context())
        snapshot = adapter.snapshot()
        self.assertEqual(adapter.truth().connection["blocked"], word)
        self.assertEqual((result.outcome, result.error, result.cancelled, result.components, result.frame),
                         ("uncertain", word, True, ("uncertain",), None))
        self.assertGreater(result.quarantine_epoch, 0)
        self.assertEqual(result.quarantine_epoch, snapshot.quarantine.epoch)
        self.assertTrue(snapshot.observation.ambiguous)
        self.assertEqual((snapshot.observation.guard_known, snapshot.observation.external_sync),
                         (known, external))
        self.assertEqual(tuple(record.outcome for record in snapshot.dispatches), ("uncertain",))
        self.assertEqual(snapshot.quarantine.dispatches, (snapshot.dispatches[-1].ordinal,))
        self.assertIsNone(adapter.read_frame()["frame"])
        self.assertEqual([command.operation for command in self.fake.commands[len(before):]], ["write-display"])
        self.assertEqual(self.fake.display["brightness"], 1)
        self.assertFalse(self.fake.packets)
        before = list(self.fake.commands)
        refused = adapter.set_power(False, context=self.context())
        self.assertEqual((refused.outcome, refused.error, refused.components), ("not-sent", word, ()))
        self.assertEqual(refused.quarantine_epoch, result.quarantine_epoch)
        self.assertEqual(adapter.snapshot().quarantine, snapshot.quarantine)
        self.assertEqual(self.fake.commands, before)

    def test_uncertain_write_preserves_observed_external_stream(self):
        self.uncertain_write_with_observation(known=True, external=True, word="syncing")

    def test_uncertain_write_preserves_unknown_guard(self):
        self.uncertain_write_with_observation(known=False, external=False, word="sync-unknown")

    def test_uncertain_write_external_stream_precedes_unknown_guard(self):
        self.uncertain_write_with_observation(known=False, external=True, word="syncing")

    def test_uncertain_write_without_higher_precedence_truth_stays_ambiguous(self):
        self.uncertain_write_with_observation(known=True, external=False, word="ambiguous-command")

    def test_protocol_and_missing_expired_or_nonboolean_contexts_are_inert(self):
        adapter = self.ready()
        self.assertIsInstance(adapter, Adapter)
        actions = (lambda context: adapter.refresh("health", context=context),
                   lambda context: adapter.reconcile(epoch=1, context=context),
                   lambda context: adapter.pairing_start(context=context),
                   lambda context: adapter.play_effect("unused", PlaySettings(), context=context),
                   lambda context: adapter.apply_colours(self.frame(), context=context),
                   lambda context: adapter.set_power(False, context=context),
                   lambda context: adapter.publish_frame({}, context=context))
        before = adapter.snapshot(), deepcopy(self.fake.commands), deepcopy(adapter._last_attempt)
        for action in actions:
            for context in (None, DispatchContext(self.clock().mono, lambda: True),
                            self.context(current=lambda: "unverified")):
                result = action(context)
                self.assertEqual((result.outcome, result.error, result.components),
                                 ("not-sent", "deadline-exceeded", ()))
        self.assertEqual((adapter.snapshot(), self.fake.commands, adapter._last_attempt), before)

    def test_stop_in_quarantine_cancels_without_writing_or_clearing_epoch(self):
        adapter, quarantine = self.uncertain_off()
        before = list(self.fake.commands)
        result = adapter.set_power(False, stop=True, context=self.context())
        self.assertEqual((result.outcome, result.error, result.cancelled, result.components),
                         ("not-sent", "ambiguous-command", True, ()))
        self.assertEqual(result.quarantine_epoch, quarantine.epoch)
        self.assertEqual(adapter.snapshot().quarantine, quarantine)
        self.assertEqual(self.fake.commands, before)
        self.assertIsNone(adapter.read_frame()["frame"])

    def test_pairing_and_refresh_never_clear_quarantine(self):
        adapter, quarantine = self.uncertain_off()
        self.clock.advance(5)
        result = adapter.pairing_start(context=self.context())
        self.assertEqual((result.outcome, result.pairing.paired), ("accepted", True))
        for surface in ("health", "layout", "effect-list", "current"):
            result = adapter.refresh(surface, context=self.context())
            self.assertIsInstance(result, DispatchResult)
            self.assertEqual(adapter.snapshot().quarantine, quarantine)
            self.assertEqual(result.quarantine_epoch, quarantine.epoch)
        self.assertIsNone(adapter.snapshot().reconciliation)

    def test_epoch_clearance_is_a7_detached_actual_state_and_leaves_playback_stopped(self):
        adapter, quarantine = self.uncertain_off()
        before = list(self.fake.commands)
        refused = adapter.reconcile(epoch=quarantine.epoch + 1, context=self.context())
        self.assertEqual((refused.outcome, refused.error), ("not-sent", "ambiguous-command"))
        self.assertEqual(self.fake.commands, before)
        self.clock.advance(5)
        result = adapter.reconcile(epoch=quarantine.epoch, context=self.context())
        snapshot = adapter.snapshot()
        self.assertEqual((result.outcome, result.error, result.quarantine_epoch, result.frame),
                         ("accepted", None, None, None))
        self.assertIsNone(snapshot.quarantine)
        self.assertTrue(snapshot.reconciliation.cleared_by_relaxation)
        self.assertFalse(snapshot.reconciliation.qualifies(quarantine))
        self.assertFalse(snapshot.reconciliation.ordered)
        self.assertEqual(snapshot.reconciliation.epoch, quarantine.epoch)
        self.assertEqual(snapshot.reconciliation.state["display"]["brightness"], 1)
        self.assertTrue(snapshot.dispatches[-1].cleared_by_relaxation)
        snapshot.reconciliation.state.clear()
        self.assertTrue(adapter.snapshot().reconciliation.state)
        self.assertFalse(adapter._run_active)
        self.assertIsNone(adapter.read_frame()["frame"])

    def test_wrong_epoch_after_recovery_window_keeps_quarantine(self):
        adapter, quarantine = self.uncertain_off()
        self.clock.advance(5)
        before = adapter.snapshot(), deepcopy(adapter._state.data), list(self.fake.commands)
        result = adapter.reconcile(epoch=quarantine.epoch + 1, context=self.context())
        self.assertEqual((result.outcome, result.error, result.quarantine_epoch, result.components, result.frame),
                         ("not-sent", "ambiguous-command", quarantine.epoch, (), None))
        self.assertEqual((adapter.snapshot(), adapter._state.data, self.fake.commands), before)
        self.assertEqual(adapter.snapshot().quarantine, quarantine)
        self.assertIsNone(adapter.snapshot().reconciliation)
        self.assertIsNone(adapter.read_frame()["frame"])
        # A matching call can clear immediately: the refusal above was not
        # caused by an unelapsed recovery window or another recovery guard.
        cleared = adapter.reconcile(epoch=quarantine.epoch, context=self.context())
        self.assertEqual((cleared.outcome, cleared.error), ("accepted", None))
        self.assertIsNone(adapter.snapshot().quarantine)
        self.assertEqual(adapter.snapshot().reconciliation.epoch, quarantine.epoch)

    def test_old_relaxation_record_cannot_clear_a_new_a9_epoch(self):
        adapter, quarantine = self.uncertain_off()
        self.clock.advance(5)
        self.assertIsNone(adapter.reconcile(epoch=quarantine.epoch, context=self.context()).error)
        for brightness in (20, 1):
            self.fake.display["brightness"] = brightness
            self.clock.advance(5)
            adapter.refresh("current", context=self.context())
        snapshot = adapter.snapshot()
        self.assertGreater(snapshot.quarantine.epoch, quarantine.epoch)
        self.assertEqual(snapshot.reconciliation.epoch, quarantine.epoch)
        before = list(self.fake.commands)
        result = adapter.reconcile(epoch=quarantine.epoch, context=self.context())
        self.assertEqual(result.error, "ambiguous-command")
        self.assertEqual(adapter.snapshot().quarantine, snapshot.quarantine)
        self.assertEqual(self.fake.commands, before)

    def test_stop_without_context_cancels_and_listed_only_changes_nothing(self):
        adapter = self.ready()
        self.assertIsNone(adapter.apply_colours(self.frame(), context=self.context()).error)
        before = adapter.snapshot().generation, list(self.fake.commands)
        result = adapter.set_power(False, stop=True)
        self.assertEqual((result.outcome, result.error, result.cancelled),
                         ("not-sent", "deadline-exceeded", True))
        self.assertGreater(adapter.snapshot().generation, before[0])
        self.assertEqual(self.fake.commands, before[1])
        self.assertIsNone(adapter.read_frame()["frame"])
        adapter.config = replace(adapter.config, listed_only=True)
        before = adapter.snapshot(), list(self.fake.commands)
        result = adapter.set_power(False, stop=True)
        self.assertEqual((result.outcome, result.error, result.cancelled),
                         ("not-sent", "listed-only", False))
        self.assertEqual((adapter.snapshot(), self.fake.commands), before)

    def test_partial_batch_and_definite_rejection_are_returned_without_side_channels(self):
        for fault, expected in (("udp", ("known-partial", "device-unreachable", ("accepted", "not-sent"))),
                                ("unauthorized", ("definitely-rejected", "needs-secret", ("definitely-rejected",))),
                                ("before-send", ("not-sent", "device-unreachable", ("not-sent",)))):
            with self.subTest(fault=fault):
                adapter = self.ready()
                self.fake.udp_ok = fault != "udp"
                self.fake.fault = None if fault == "udp" else fault
                self.fake.fault_operation = "write-start"
                result = adapter.apply_colours(self.frame(), context=self.context())
                self.assertEqual((result.outcome, result.error, result.components), expected)
                self.assertIsNone(result.frame)
                self.assertIsNone(adapter.read_frame()["frame"])
                self.assertIsNone(adapter.snapshot().quarantine)

    def test_original_receipt_is_not_restarted_after_key_loading(self):
        adapter = self.ready()
        key_read = adapter._key.read
        def delayed():
            self.clock.advance(3)
            return key_read()
        before = list(self.fake.commands)
        with patch.object(adapter._key, "read", side_effect=delayed):
            result = adapter.apply_colours(self.frame(), context=self.context())
        self.assertEqual((result.outcome, result.error), ("not-sent", "deadline-exceeded"))
        self.assertEqual(self.fake.commands, before)
        self.assertIsNone(adapter.snapshot().quarantine)

    def test_one_receipt_bounds_every_restore_component(self):
        adapter = self.ready()
        self.assertIsNone(adapter.set_power(False, context=self.context()).error)
        before = list(self.fake.commands)
        result = adapter.start_stream(context=self.context(.5))
        self.assertEqual((result.outcome, result.error), ("not-sent", "deadline-exceeded"))
        self.assertEqual(self.fake.commands, before)
        self.assertIsNone(adapter._session)
        self.assertIsNotNone(adapter._state.data["saved"])

    def test_receipt_expiry_during_durable_clearance_retains_recoverable_quarantine(self):
        adapter, quarantine = self.uncertain_off()
        self.clock.advance(5)
        update = adapter._state.update
        def delayed(**changes):
            value = update(**changes)
            if "pending" in changes and changes["pending"] is None:
                self.clock.advance(3)
            return value
        with patch.object(adapter._state, "update", side_effect=delayed):
            result = adapter.reconcile(epoch=quarantine.epoch, context=self.context())
        self.assertIsNotNone(result.error)
        self.assertIsNotNone(adapter.snapshot().quarantine)
        self.assertIsNotNone(adapter._state.data["pending"])
        self.assertIsNone(adapter.snapshot().reconciliation)
        self.clock.advance(5)
        result = adapter.reconcile(epoch=adapter.snapshot().quarantine.epoch, context=self.context())
        self.assertIsNone(result.error)
        self.assertIsNone(adapter.snapshot().quarantine)

    def test_cancellation_at_udp_budget_admission_fences_the_next_handoff(self):
        adapter = self.ready()
        datagram = adapter._budget.datagram
        def cancelled():
            value = datagram()
            adapter.cancel()
            return value
        with patch.object(adapter._budget, "datagram", side_effect=cancelled):
            result = adapter.apply_colours(self.frame(), context=self.context())
        self.assertEqual((result.outcome, result.error, result.components),
                         ("known-partial", "deadline-exceeded", ("accepted", "not-sent")))
        self.assertFalse(self.fake.packets)

    def test_busy_refresh_is_a_local_skip_and_does_not_consume_poll_slot(self):
        adapter = self.ready()
        self.clock.advance(5)
        before = adapter.snapshot(), deepcopy(adapter._last_attempt), list(self.fake.commands)
        adapter._budget._permit.acquire()
        try:
            result = adapter.refresh("health", context=self.context())
        finally:
            adapter._budget.release()
        self.assertEqual((result.outcome, result.error), ("not-sent", "deadline-exceeded"))
        self.assertEqual(adapter.snapshot(), before[0])
        self.assertNotIn("health", adapter._last_attempt)
        self.assertEqual(self.fake.commands, before[2])
        self.assertIsNone(adapter.refresh("health", context=self.context()).error)

    def test_controller_cancellation_between_start_and_pixels_is_known_partial(self):
        adapter = self.ready()
        current = [True]
        run = self.fake.run
        def cancelled(*args):
            reply = run(*args)
            if args[2].endswith("/start"):
                current[0] = False
            return reply
        self.fake.run = cancelled
        result = adapter.apply_colours(self.frame(), context=self.context(current=lambda: current[0]))
        self.assertEqual((result.outcome, result.error, result.cancelled, result.components),
                         ("known-partial", "deadline-exceeded", True, ("accepted", "not-sent")))
        self.assertFalse(self.fake.packets)
        self.assertIsNone(adapter.snapshot().quarantine)

    def test_complete_handoff_fenced_before_publication_retains_acceptance(self):
        adapter = self.ready()
        current = [True]
        send = self.fake.send
        def cancelled(*args):
            value = send(*args)
            current[0] = False
            return value
        self.fake.send = cancelled
        result = adapter.apply_colours(self.frame(), context=self.context(current=lambda: current[0]))
        self.assertEqual((result.outcome, result.error, result.cancelled, result.components),
                         ("accepted", "deadline-exceeded", True, ("accepted", "accepted")))
        self.assertEqual(len(self.fake.packets), 1)
        self.assertIsNone(result.frame)
        self.assertIsNone(adapter.read_frame()["frame"])

    def test_stop_after_frame_publication_fences_returned_acceptance(self):
        adapter = self.ready()
        dispatch_result = adapter._dispatch_result
        stops = []
        def stop_after_publication(operation, *, error, value):
            if operation["published_frame"] is not None:
                self.assertIsNone(error)
                self.assertEqual(adapter.read_frame()["frame"], value)
                self.assertIsNotNone(value)
                self.assertTrue(adapter._run_active)
                # Stop cancels locally even without a receipt for device I/O.
                # This lands after publication and before result construction.
                before = adapter.snapshot().generation, list(self.fake.commands)
                stopped = adapter.set_power(False, stop=True)
                stops.append(stopped)
                self.assertEqual((stopped.outcome, stopped.error, stopped.cancelled),
                                 ("not-sent", "deadline-exceeded", True))
                self.assertGreater(adapter.snapshot().generation, before[0])
                self.assertEqual(self.fake.commands, before[1])
                self.assertIsNone(adapter.read_frame()["frame"])
            return dispatch_result(operation, error=error, value=value)
        with patch.object(adapter, "_dispatch_result", side_effect=stop_after_publication):
            result = adapter.apply_colours(self.frame(), context=self.context())
        self.assertEqual(len(stops), 1)
        self.assertEqual((result.outcome, result.error, result.cancelled, result.components),
                         ("accepted", "deadline-exceeded", True, ("accepted", "accepted")))
        self.assertEqual(len(self.fake.packets), 1)
        self.assertIsNone(result.frame)
        self.assertIsNone(adapter.read_frame()["frame"])
        self.assertFalse(adapter._run_active)
        self.assertIsNone(adapter.snapshot().quarantine)

    def test_old_failed_completion_cannot_erase_a_new_reentrant_accepted_frame(self):
        adapter = self.ready()
        self.fake.udp_ok = False
        release = adapter._operation.release
        newer = []
        def reentrant():
            release()
            if not newer:
                newer.append(None)
                self.fake.udp_ok = True
                self.clock.advance(.1)
                newer[0] = adapter.apply_colours(self.frame(), context=self.context())
        with patch.object(adapter._operation, "release", side_effect=reentrant):
            result = adapter.apply_colours(self.frame(), context=self.context())
        self.assertEqual((result.outcome, result.error), ("known-partial", "device-unreachable"))
        self.assertIsNone(result.frame)
        self.assertIsNone(newer[0].error)
        self.assertEqual(adapter.read_frame()["frame"], newer[0].frame)

    def test_returned_uncertainty_keeps_its_epoch_after_reentrant_clearance(self):
        adapter = self.ready()
        self.fake.fault, self.fake.fault_operation = "malformed", "write-display"
        dispatch_result = adapter._dispatch_result
        clearance = []
        def reentrant(operation, *, error, value):
            if not clearance:
                clearance.append(None)
                self.fake.fault = None
                self.clock.advance(5)
                clearance[0] = adapter.reconcile(epoch=adapter.snapshot().quarantine.epoch,
                                                 context=self.context())
            return dispatch_result(operation, error=error, value=value)
        with patch.object(adapter, "_dispatch_result", side_effect=reentrant):
            result = adapter.set_power(False, context=self.context())
        self.assertEqual((result.outcome, result.error, result.quarantine_epoch),
                         ("uncertain", "ambiguous-command", 1))
        self.assertIsNone(clearance[0].error)
        self.assertIsNone(adapter.snapshot().quarantine)
        self.assertTrue(adapter.snapshot().reconciliation.cleared_by_relaxation)

    def test_late_reply_reclassifies_dispatch_accounting_without_clearance(self):
        adapter = self.ready()
        self.clock.advance(1)
        self.fake.fault, self.fake.fault_operation = "late", "write-start"
        try:
            result = adapter.apply_colours(self.frame(), context=self.context(.3))
            self.assertEqual((result.outcome, result.error, result.components),
                             ("uncertain", "ambiguous-command", ("uncertain",)))
            snapshot = adapter.snapshot()
            self.assertTrue(snapshot.dispatches[-1].draining)
            self.fake.release.set()
            self.assertTrue(adapter._active["job"].done.wait(2))
            after = adapter.snapshot()
            self.assertEqual(after.quarantine, snapshot.quarantine)
            self.assertEqual(after.dispatches[-1].outcome, "accepted")
            self.assertTrue(after.dispatches[-1].late_reply)
            self.assertFalse(after.dispatches[-1].draining)
            self.assertIsNone(after.reconciliation)
            self.assertIsNone(adapter.read_frame()["frame"])
        finally:
            self.fake.release.set()

    def test_connection_precheck_and_local_methods_preserve_route_caches_and_quarantine(self):
        adapter, quarantine = self.uncertain_off()
        before = adapter.snapshot(), adapter.read_layout(), list(self.fake.commands)
        self.assertTrue(adapter.verified_direct)
        self.assertFalse(adapter.effect_list_valid(at=self.clock()))
        self.assertIsNone(adapter.connection_refusal(mode="direct", fallback=False))
        self.assertEqual(adapter.configure_connection(mode="direct", fallback=False).outcome, "accepted")
        self.assertEqual((adapter.snapshot(), adapter.read_layout(), self.fake.commands), before)
        for mode, fallback, word in (("home-assistant", False, "ha-unbound"),
                                     ("direct", True, "ha-unbound"), ("direct", 1, "bad-request")):
            self.assertEqual(adapter.connection_refusal(mode=mode, fallback=fallback), word)
            self.assertEqual(adapter.configure_connection(mode=mode, fallback=fallback).error, word)
        self.assertEqual(adapter.clear_frame().outcome, "accepted")
        self.assertTrue(adapter.cancel().cancelled)
        self.assertEqual(adapter.snapshot().quarantine, quarantine)
        self.assertEqual(self.fake.commands, before[2])

    def test_frame_remap_changes_only_program_and_uses_shared_time_hash(self):
        adapter = self.ready()
        self.clock.wall = 1000.12345
        result = adapter.apply_colours(self.frame(), context=self.context())
        self.assertEqual(result.frame["sent"]["at"], 1000.1234)
        frame = deepcopy(result.frame)
        frame["sent"]["program"] = "reference-scene"
        frame["sent"].pop("frame")
        frame["sent"]["frame"] = revision(frame)
        before = list(self.fake.commands), list(self.fake.packets)
        remapped = adapter.publish_frame(frame, context=self.context())
        self.assertEqual((remapped.outcome, remapped.error, remapped.frame), ("accepted", None, frame))
        remapped.frame["samples"].clear()
        self.assertEqual(adapter.read_frame()["frame"], frame)
        tampered = deepcopy(frame)
        tampered["samples"][0]["colour"] = {"ct": 370}
        self.assertEqual(adapter.publish_frame(tampered, context=self.context()).error, "bad-request")
        adapter.clear_frame()
        self.assertEqual(adapter.publish_frame(frame, context=self.context()).error, "bad-request")
        self.assertEqual((self.fake.commands, self.fake.packets), before)


class RuntimeSeamTests(SkyFixture, unittest.TestCase):
    def row(self):
        adapter = self.ready()
        # A fresh explicit runtime directory cannot adopt the fixture's old pin.
        directory = self.state_path / "runtime"
        directory.mkdir(mode=0o700)
        public = LightConfig(adapter.config, "Reference Sky", "effects",
                             (DeviceRef("mac", "02:00:00:00:00:01"),), ("reference-canvas",))
        return SimpleNamespace(public=public, endpoint=SimpleNamespace(address="127.0.0.1", port=4343),
                               credential=SimpleNamespace(path=self.key), options={"state_directory": str(directory)},
                               end_foreign=self.foreign_ends.append)

    def test_inert_construction_metadata_binding_and_single_runtime_owner(self):
        row = self.row()
        with patch("service.adapters.lametric_sky.socket.socket", side_effect=AssertionError("no network")), \
             patch("service.adapters.lametric_sky.OwnerKeyFile.read", side_effect=AssertionError("no key load")):
            adapter = build_runtime_adapter(row)
        self.addCleanup(adapter.close)
        self.assertIsInstance(adapter, Adapter)
        self.assertEqual(adapter.truth().state, "needs-secret")
        adapter._end_foreign({"reason": "foreign", "look": "none"})
        self.assertEqual(self.foreign_ends, [{"reason": "foreign", "look": "none"}])
        for name in ("sky-runtime.lock", "sky-binding.json"):
            self.assertEqual((Path(row.options["state_directory"]) / name).stat().st_mode & 0o777, 0o600)
        self.assertRefused("bad-request", lambda: build_runtime_adapter(row))

        adapter.close()
        second = build_runtime_adapter(row)
        self.addCleanup(second.close)
        second.close()
        row.endpoint.address = "192.0.2.1"
        self.assertRefused("bad-request", lambda: build_runtime_adapter(row))

    def test_exact_legacy_binding_migrates_with_pending_state_then_allows_display_edits(self):
        row = self.row()
        self.fake.fault, self.fake.fault_operation = "after-send", "write-start"
        self.assertRefused("ambiguous-command", self.mutation)
        pending = deepcopy(self.adapter._state.data)
        self.assertTrue(pending["pending"])
        pending["recovery"] = dict(k=2, last_suspicion=self.clock().wall, epoch=3,
            journal=[dict(code="suspected-late-write", light="sky", k=2, epoch=3)])
        pending["monitor"] = [dict(target=dict(status="stopped"), dispatch="0" * 32, baseline=False, consumed=True)]
        adapter = build_runtime_adapter(row)
        adapter._state.update(**pending)
        adapter._pin.update(pin="0" * 64)  # Synthetic pin, never a device authority.
        adapter.close()
        directory = Path(row.options["state_directory"])
        binding_file = directory / "sky-binding.json"
        state_file = directory / "sky-state.json"
        pin_file = directory / "sky-pin.json"
        pin_before = pin_file.read_bytes()
        legacy = revision(dict(identity=asdict(row.public), credential=str(row.credential.path),
            address=row.endpoint.address, port=row.endpoint.port))
        binding_file.write_text(json.dumps(dict(binding=legacy)))
        before = state_file.read_bytes()
        with patch("socket.socket", side_effect=AssertionError("fakes only")), \
             patch("service.adapters.lametric_sky.OwnerKeyFile.read", side_effect=AssertionError("no key load")):
            restored = build_runtime_adapter(row)
            self.assertEqual(restored._state.data, pending)
            self.assertIsNotNone(restored.snapshot().quarantine)
            self.assertEqual(state_file.read_bytes(), before)
            self.assertEqual(pin_file.read_bytes(), pin_before)
            physical = binding_file.read_bytes()
            self.assertNotEqual(json.loads(physical)["binding"], legacy)
            restored.close()
            row.public = replace(row.public, name="Renamed Sky", adapter=replace(row.public.adapter,
                house_enabled=True, fallback=True))
            row.credential.path = row.credential.path.with_name("relocated-key-test-only")
            renamed = build_runtime_adapter(row)
            self.assertEqual(renamed._state.data, pending)
            self.assertEqual(state_file.read_bytes(), before)
            self.assertEqual(pin_file.read_bytes(), pin_before)
            self.assertEqual(binding_file.read_bytes(), physical)
            renamed.close()

    def test_physical_changes_refuse_current_and_legacy_binding_without_rewriting(self):
        for legacy in (False, True):
            for change in ("device", "output", "owner", "address", "port"):
                with self.subTest(legacy=legacy, change=change):
                    row = self.row()
                    adapter = build_runtime_adapter(row)
                    adapter.close()
                    path = Path(row.options["state_directory"]) / "sky-binding.json"
                    if legacy:
                        path.write_text(json.dumps(dict(binding=revision(dict(identity=asdict(row.public),
                            credential=str(row.credential.path), address=row.endpoint.address, port=row.endpoint.port)))))
                    before = path.read_bytes()
                    if change == "device":
                        row.public = replace(row.public, devices=(DeviceRef("mac", "02:00:00:00:00:09"),))
                    elif change == "output":
                        row.public = replace(row.public, physical_outputs=("different-canvas",))
                    elif change == "owner":
                        row.public = replace(row.public, adapter=replace(row.public.adapter, credential_owner="different"))
                    elif change == "address":
                        row.endpoint.address = "192.0.2.1"
                    else:
                        row.endpoint.port += 1
                    with patch("socket.socket", side_effect=AssertionError("fakes only")):
                        self.assertRefused("bad-request", lambda: build_runtime_adapter(row))
                    self.assertEqual(path.read_bytes(), before)

    def test_missing_state_or_inline_authority_and_listed_only_fail_before_construction(self):
        row = self.row()
        for options in ({}, dict(row.options, key="TEST-ONLY-INLINE-REFUSED"),
                        {"state_directory": "relative"}, dict(row.options, reset_pin=1)):
            row.options = options
            self.assertRefused("bad-request", lambda: build_runtime_adapter(row))
        row.public = replace(row.public, adapter=replace(row.public.adapter, listed_only=True))
        with patch("service.adapters.lametric_sky.os.open", side_effect=AssertionError("no file access")):
            self.assertRefused("listed-only", lambda: build_runtime_adapter(row))


if __name__ == "__main__":
    unittest.main()
