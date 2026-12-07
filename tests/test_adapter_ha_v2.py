"""HA interface-v2 and A9 regression evidence; exclusively injected peers."""

from copy import deepcopy
from dataclasses import replace
import inspect
import json
from pathlib import Path
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from service.adapters.base import Adapter, AdapterConfig, AdapterError, DispatchContext, DispatchResult, Moment, revision
from service.adapters.ha_recovery import HARecoveryFile, HARecoveryJournal
from service.adapters.home_assistant import HomeAssistantAdapter, HomeAssistantClient, HTTPReply
from service.adapters.lametric_sky_ha import LaMetricSkyHAAdapter
from fakes.ha_fake import MemoryRecoveryStore
from ha_test_support import bounded_abort_tests
from test_adapter_ha_shared import fixture, frame
from test_adapter_ha_recovery import uncertain
from test_adapter_ha_r4 import profiled


def context(adapter, seconds=10, current=lambda: True):
    return DispatchContext(adapter.clock().mono + seconds, current)


def refresh(adapter):
    return adapter.refresh("health", context=context(adapter))


def cleared_fixture(**kwargs):
    adapter, client, core, clock = fixture(**kwargs)
    uncertain(adapter, client, core, clock, done=True)
    core.availability(0, "off")
    core.qualifying_reports = True
    clock.advance(client.binding.profile.window)
    result = refresh(adapter)
    assert result.error is None and not adapter.observe().ambiguous
    return adapter, client, core, clock


class InterfaceV2Tests(unittest.TestCase):
    def test_mutator_signatures_expose_keyword_context_and_original_arguments(self):
        for sky in (False, True):
            adapter, client, core, clock = fixture(sky=sky)
            calls = (
                ("refresh", ("health",), {}),
                ("apply_colours", (frame(adapter),), {}),
                ("play_effect", ("invalid", frame(adapter).settings), {}),
                ("set_power", (False,), dict(stop=True, brightness=100)),
                ("pairing_start", (), {}),
                ("reconcile", (), dict(epoch=1)),
                ("publish_frame", ({},), {}),
            )
            for name, args, kwargs in calls:
                with self.subTest(sky=sky, method=name):
                    signature = inspect.signature(getattr(adapter, name))
                    parameter = signature.parameters["context"]
                    self.assertEqual(parameter.kind, inspect.Parameter.KEYWORD_ONLY)
                    self.assertIsNone(parameter.default)
                    bound = signature.bind(*args, context=context(adapter), **kwargs)
                    self.assertIsInstance(bound.arguments["context"], DispatchContext)
                    unbound = inspect.signature(getattr(type(adapter), name))
                    self.assertEqual(next(iter(unbound.parameters)), "self")
                    self.assertIn("context", unbound.parameters)

    def test_all_mutators_require_context_and_return_classified_results(self):
        for sky in (False, True):
            adapter, client, core, clock = fixture(sky=sky)
            self.assertIsInstance(adapter, Adapter)
            before = deepcopy((core.calls, core.reads))
            for action in (lambda: adapter.refresh("health"), lambda: adapter.apply_colours(frame(adapter)),
                           lambda: adapter.play_effect("invalid", frame(adapter).settings),
                           lambda: adapter.set_power(False), adapter.pairing_start,
                           lambda: adapter.reconcile(epoch=1), lambda: adapter.publish_frame({})):
                result = action()
                self.assertIsInstance(result, DispatchResult)
                self.assertEqual((result.outcome, result.error), ("not-sent", "deadline-exceeded"))
            self.assertEqual((core.calls, core.reads), before)
            self.assertFalse(hasattr(adapter, "last_dispatch"))
            self.assertFalse(hasattr(client, "last_dispatch"))

    def test_original_deadline_covers_guard_wait_components_and_publication(self):
        adapter, client, core, clock = fixture(hue=True)
        received = DispatchContext.from_receipt(clock(), lambda: True)
        clock.advance(2.5)
        deadlines = []
        original = core.read_guard
        def guard(**kwargs):
            deadlines.append(kwargs["deadline"])
            return original(**kwargs)
        adapter._hue_guard = SimpleNamespace(read_guard=guard)
        def finish(*args): clock.advance(.5)
        core.after = finish
        result = adapter.apply_colours(frame(adapter), context=received)
        self.assertEqual((result.outcome, result.error, result.cancelled), ("accepted", "deadline-exceeded", True))
        self.assertEqual(result.components, ("accepted",))
        self.assertTrue(deadlines)
        self.assertTrue(all(d <= received.deadline for d in deadlines))
        self.assertIsNone(adapter.read_frame()["frame"])
        self.assertEqual(len(core.calls), 1)

    def test_expired_stop_cancels_without_transport_or_quarantine_clearance(self):
        adapter, client, core, clock = fixture()
        result = adapter.apply_colours(frame(adapter), context=context(adapter))
        self.assertEqual(result.outcome, "accepted")
        before = len(core.calls)
        result = adapter.set_power(False, stop=True, context=DispatchContext(clock().mono, lambda: True))
        self.assertEqual((result.outcome, result.error, result.cancelled), ("not-sent", "deadline-exceeded", True))
        self.assertIsNone(adapter.read_frame()["frame"])
        self.assertEqual(len(core.calls), before)
        uncertain(adapter, client, core, clock, done=True)
        epoch = adapter.snapshot().quarantine.epoch
        result = adapter.set_power(False, stop=True, context=context(adapter))
        self.assertEqual((result.outcome, result.error, result.cancelled, result.quarantine_epoch),
                         ("not-sent", "ambiguous-command", True, epoch))

    def test_snapshots_local_commits_and_shared_time_hash_are_detached(self):
        adapter, client, core, clock = fixture()
        clock.wall = 1000.00005
        result = adapter.apply_colours(frame(adapter), context=context(adapter))
        self.assertEqual(result.frame["sent"]["at"], 1000)
        remapped = deepcopy(result.frame)
        remapped["sent"]["program"] = "reference-scene"
        sent = {k: v for k, v in remapped["sent"].items() if k != "frame"}
        remapped["sent"]["frame"] = revision(dict(sent=sent, samples=remapped["samples"]))
        result = adapter.publish_frame(remapped, context=context(adapter))
        self.assertEqual(result.frame, remapped)
        result.frame["samples"].clear()
        self.assertTrue(adapter.read_frame()["frame"]["samples"])
        before = deepcopy((core.calls, core.reads))
        generation = adapter.snapshot().generation
        self.assertIsNone(adapter.connection_refusal(mode="home-assistant", fallback=True))
        self.assertEqual(adapter.configure_connection(mode="home-assistant", fallback=True).outcome, "accepted")
        self.assertEqual(adapter.snapshot().generation, generation)
        self.assertEqual(adapter.clear_frame().outcome, "accepted")
        self.assertTrue(adapter.cancel().cancelled)
        self.assertEqual((core.calls, core.reads), before)
        self.assertEqual(adapter.publish_frame(remapped, context=context(adapter)).error, "bad-request")

    def test_failed_or_skipped_refresh_is_not_success_shaped(self):
        adapter, client, core, clock = fixture()
        before = adapter.observe()
        client._request_active = True
        result = refresh(adapter)
        self.assertEqual((result.outcome, result.error), ("not-sent", "deadline-exceeded"))
        self.assertEqual(adapter.observe(), before)
        client._request_active = False
        core.offline = True
        result = refresh(adapter)
        self.assertEqual((result.outcome, result.error), ("not-sent", "device-unreachable"))
        self.assertIsNone(adapter.snapshot().quarantine)

    def test_reconciliation_snapshot_has_epoch_and_relaxation_provenance(self):
        adapter, client, core, clock = cleared_fixture()
        snapshot = adapter.snapshot()
        self.assertIsNone(snapshot.quarantine)
        self.assertTrue(snapshot.reconciliation.cleared_by_relaxation)
        self.assertFalse(snapshot.reconciliation.ordered)
        self.assertEqual(set(snapshot.reconciliation.state), {"entity:0"})
        snapshot.reconciliation.state.clear()
        self.assertTrue(adapter.snapshot().reconciliation.state)
        self.assertTrue(adapter.snapshot().dispatches[-1].cleared_by_relaxation)
        self.assertEqual(adapter.reconcile(epoch=snapshot.reconciliation.epoch, context=context(adapter)).error,
                         "deadline-exceeded")

    def test_journal_io_does_not_hold_snapshot_lock_and_late_commit_is_adopted(self):
        adapter, client, core, clock = fixture()
        uncertain(adapter, client, core, clock, done=True)
        core.qualifying_reports = True
        clock.advance(client.binding.profile.window)
        epoch = adapter.snapshot().quarantine.epoch
        save = core.recovery_store.save
        snapshot_finished = threading.Event()
        observed_at = clock()
        def delayed(value):
            if not value["quarantined"]:
                reader = threading.Thread(target=lambda: (adapter.snapshot(), snapshot_finished.set()), daemon=True)
                reader.start()
                if not snapshot_finished.wait(1):
                    raise AssertionError("snapshot waited behind journal I/O")
                clock.advance(11)
            save(value)
        core.recovery_store.save = delayed
        result = adapter.reconcile(epoch=epoch, context=context(adapter))
        self.assertTrue(snapshot_finished.is_set())
        self.assertEqual((result.outcome, result.error), ("not-sent", "deadline-exceeded"))
        self.assertTrue(adapter.observe().ambiguous)
        self.assertFalse(client.recovery.value["quarantined"])
        result = adapter.reconcile(epoch=epoch, context=context(adapter))
        self.assertIsNone(result.error)
        self.assertFalse(adapter.observe().ambiguous)
        self.assertEqual(adapter.snapshot().reconciliation.observed, observed_at)
        self.assertEqual(adapter.observe().ha_health, observed_at.mono)

    def test_crash_after_presend_marker_restores_a_real_epoch_and_accounting(self):
        adapter, client, core, clock = fixture()
        client.recovery.mark("reference-dispatch", "turn_on", dict(entity_id=list(client.binding.entities)))
        self.assertEqual(client.recovery.value["epoch"], 0)
        restarted = HomeAssistantClient(client.binding, core, clock=clock, budget=client._budget,
            recovery_store=core.recovery_store, observe_recovery=core.observe_recovery, dedicated_user="reference_user")
        other = HomeAssistantAdapter(adapter.config, restarted, clock=clock)
        snapshot = other.snapshot()
        self.assertGreaterEqual(snapshot.quarantine.epoch, 1)
        self.assertEqual(snapshot.quarantine.dispatches, (1,))
        self.assertEqual(snapshot.dispatches[0].outcome, "uncertain")
        core.qualifying_reports = True
        clock.advance(restarted.binding.profile.window)
        refresh(other)
        self.assertFalse(other.observe().ambiguous)


class ReviewRegressions(unittest.TestCase):
    def test_missing_or_corrupt_recovery_journal_projects_quarantine_and_refuses_output(self):
        for sky in (False, True):
            for kind in ("missing", "corrupt"):
                with self.subTest(sky=sky, journal=kind), tempfile.TemporaryDirectory() as directory:
                    adapter, old, core, clock = fixture(sky=sky)
                    path = Path(directory) / "ha-recovery.json"
                    if kind == "corrupt":
                        path.write_bytes(b"not-json")
                        path.chmod(0o600)
                    client = HomeAssistantClient(old.binding, core, clock=clock, budget=old._budget,
                        recovery_store=HARecoveryFile(path), observe_recovery=core.observe_recovery,
                        dedicated_user="reference_user")
                    other = (LaMetricSkyHAAdapter(adapter.config, ha=client, clock=clock) if sky else
                             HomeAssistantAdapter(adapter.config, client, clock=clock))
                    self.assertTrue(client.recovery.failed)
                    epoch = other.snapshot().quarantine.epoch
                    self.assertGreaterEqual(epoch, 1)
                    core.qualifying_reports = True
                    clock.advance(10000)
                    refresh(other)
                    self.assertTrue(other.observe().ambiguous)
                    self.assertEqual(other.truth().state, "offline")
                    self.assertEqual(other.truth().connection["blocked"], "ambiguous-command")
                    for action in (lambda: other.apply_colours(frame(other), context=context(other)),
                                   lambda: other.set_power(False, context=context(other))):
                        result = action()
                        self.assertEqual((result.outcome, result.error, result.quarantine_epoch),
                                         ("not-sent", "ambiguous-command", epoch))
                    self.assertIsNone(other.read_frame()["frame"])
                    self.assertEqual(core.calls, [])
                    if kind == "corrupt":
                        self.assertEqual(path.read_bytes(), b"not-json")
                    else:
                        self.assertFalse(path.exists())

    def test_relaxation_requires_verified_closure_for_every_pending_dispatch(self):
        adapter, client, core, clock = fixture()
        exchange = uncertain(adapter, client, core, clock)
        unclosed = next(iter(client.recovery.value["pending"]))
        # Another dispatch is closed; that cannot stand in for this one.
        client.recovery.mark("closed-reference", "turn_on", dict(entity_id=list(client.binding.entities)))
        client._closed_dispatches["closed-reference"] = clock().mono
        exchange.reply = HTTPReply(200, [])
        exchange.completed_mono = clock().mono
        exchange.done.set()
        client.drain_replies()
        self.assertEqual(client._drains, {})
        self.assertNotIn(unclosed, client._closed_dispatches)
        self.assertEqual(set(client._closed_dispatches), {"closed-reference"})
        pending = deepcopy(client.recovery.value["pending"])
        core.qualifying_reports = True
        clock.advance(client.binding.profile.window)
        # Call directly: an incidental KeyError is a failure, not a refusal.
        with patch.object(client, "_device_evidence", wraps=client._device_evidence) as observe:
            evidence = client.relaxed_observation(client.recovery.value["epoch"],
                deadline=clock().mono + 10, is_current=lambda: True)
        self.assertIsNone(evidence)
        observe.assert_not_called()
        self.assertEqual(client.recovery.value["pending"], pending)
        self.assertTrue(adapter.observe().ambiguous)

    def test_hue_guard_only_provider_cannot_bind_select_or_dispatch(self):
        adapter, old, core, clock = profiled("hue")
        client = HomeAssistantClient(old.binding, core, clock=clock, budget=old._budget,
            recovery_store=MemoryRecoveryStore(), dedicated_user="reference_user")
        guard_only = SimpleNamespace(read_guard=core.read_guard)
        other = HomeAssistantAdapter(adapter.config, client, clock=clock, hue_guard=guard_only)
        self.assertFalse(other.observe().ha_bound)
        self.assertEqual(other.truth().connection["blocked"], "sync-unknown")
        other._guard_read(clock().mono + 2, lambda: True)
        self.assertEqual(other.truth().connection["blocked"], "ha-unbound")
        with self.assertRaises(AdapterError) as caught: client.validate_selection()
        self.assertEqual(caught.exception.word, "ha-unbound")
        result = other.set_power(False, context=context(other))
        self.assertEqual((result.outcome, result.error), ("not-sent", "ha-unbound"))
        with self.assertRaises(AdapterError) as caught:
            HomeAssistantAdapter(replace(adapter.config, mode="direct", fallback=True), client,
                selected_fallback=True, clock=clock, hue_guard=guard_only)
        self.assertEqual(caught.exception.word, "ha-unbound")
        self.assertEqual(core.calls, [])

    def test_constructor_wires_hue_light_read_before_selection(self):
        adapter, old, core, clock = profiled("hue")
        client = HomeAssistantClient(old.binding, core, clock=clock, budget=old._budget,
            recovery_store=MemoryRecoveryStore(), dedicated_user="reference_user")
        other = HomeAssistantAdapter(replace(adapter.config, mode="direct", fallback=True), client,
            selected_fallback=True, clock=clock, hue_guard=core)
        self.assertIs(client._hue_recovery, core.read_light_state)
        self.assertTrue(other.observe().ha_bound)
        refresh(other)
        uncertain(other, client, core, clock, done=True)
        clock.advance(client.binding.profile.window)
        self.assertIsNone(refresh(other).error)
        self.assertFalse(other.observe().ambiguous)
        self.assertTrue(core.direct_reads)

    def test_off_then_on_during_pending_write_cancels_before_coalescing(self):
        ended = []
        adapter, client, core, clock = fixture(ended=ended)
        client.subscribe()
        adapter.apply_colours(frame(adapter), context=context(adapter))
        adapter.poll_events()
        observed = []
        def during(*args):
            adapter.poll_events()  # pending self-echo needs correlation
            state = deepcopy(core._states[client.binding.entities[0]])
            state["state"] = "off"
            core.emit(state=state)
            adapter.poll_events()
            observed.append(adapter.read_frame()["frame"])
            state["state"] = "on"
            core.emit(state=state)
            adapter.poll_events()
        core.after = during
        result = adapter.apply_colours(frame(adapter), context=context(adapter))
        self.assertEqual(observed, [None])
        self.assertEqual(ended, [True])
        self.assertEqual((result.outcome, result.error), ("accepted", "deadline-exceeded"))
        self.assertIsNone(adapter.read_frame()["frame"])
        self.assertLessEqual(len(client._buffered), len(client.binding.observed_entities))
        self.assertEqual(len(core.calls), 2)


class BackoffTests(unittest.TestCase):
    def suspect(self, adapter, core):
        core.availability(0, "on")
        result = refresh(adapter)
        self.assertIsNone(result.error)
        self.assertTrue(adapter.observe().ambiguous)

    def test_unchanged_control_matching_old_command_is_not_a_new_transition(self):
        adapter, client, core, clock = fixture()
        uncertain(adapter, client, core, clock, done=True)
        core.qualifying_reports = True
        clock.advance(client.binding.profile.window)
        self.assertIsNone(refresh(adapter).error)
        self.assertFalse(adapter.observe().ambiguous)
        record = deepcopy(client.recovery.value["cleared"])
        epoch = record["epoch"]
        # A newer intent differs, while the observation still equals the
        # clearance baseline and matches the unconsumed old command.
        result = adapter.apply_colours(frame(adapter, dict(hue=120, sat=100)), context=context(adapter))
        self.assertIsNone(result.error)
        core.state(0, hs_color=[90, 100])
        entity = client.binding.entities[0]
        state = core._states[entity]
        self.assertEqual(client._control(record["baseline"][entity]), client._control(state))
        command = record["commands"][0]
        self.assertTrue(client._matches(command["service"], command["body"], state))
        self.assertFalse(client._matches(*client._intent[entity], state))
        check = lambda: client.suspected_late_write(deadline=clock().mono + 10, is_current=lambda: True)
        for _ in range(2):
            self.assertFalse(check())
        self.assertEqual(client.recovery.value["epoch"], epoch)
        self.assertEqual(client.recovery.value["incidents"], [])
        self.assertEqual(client.recovery.value["cleared"]["commands"], record["commands"])
        # A real intervening transition makes the same old command eligible.
        core.availability(0, "off")
        self.assertFalse(check())
        core.availability(0, "on")
        with self.assertLogs("service.adapters.home_assistant", level="WARNING"):
            self.assertTrue(check())
        self.assertEqual(client.recovery.value["epoch"], epoch + 1)

    def test_idle_adapter_suspicion_skips_foreign_callback(self):
        for sky in (False, True):
            with self.subTest(sky=sky):
                ended = []
                adapter, client, core, clock = cleared_fixture(sky=sky, ended=ended)
                self.assertIsNone(adapter.read_frame()["frame"])
                with self.assertLogs("service.adapters.home_assistant", level="WARNING"):
                    self.suspect(adapter, core)
                self.assertEqual(ended, [])
                self.assertIsNone(adapter.read_frame()["frame"])
                self.assertTrue(client.recovery.value["quarantined"])

    def test_suspicion_without_pending_dispatch_recovers_and_deduplicates(self):
        adapter, client, core, clock = cleared_fixture()
        before = adapter.snapshot().generation
        with self.assertLogs("service.adapters.home_assistant", level="WARNING") as logs:
            self.suspect(adapter, core)
        self.assertIn("light=reference k=1 epoch=2", logs.output[0])
        self.assertGreater(adapter.snapshot().generation, before)
        value = client.recovery.value
        self.assertEqual(value["pending"], {})
        self.assertEqual(value["backoff"]["k"], 1)
        self.assertEqual(value["cleared"]["commands"], [])
        epoch = value["epoch"]
        window = 2 * client.binding.profile.window
        clock.advance(window - .001)
        refresh(adapter)
        self.assertTrue(adapter.observe().ambiguous)
        clock.advance(.001)
        refresh(adapter)
        self.assertFalse(adapter.observe().ambiguous)
        for _ in range(5): refresh(adapter)
        self.assertEqual(client.recovery.value["epoch"], epoch)
        self.assertEqual(len(client.recovery.value["incidents"]), 1)
        self.assertIsNone(adapter.read_frame()["frame"])
        self.assertEqual(adapter.apply_colours(frame(adapter), context=context(adapter)).outcome, "accepted")

    def test_window_doubles_saturates_and_never_shortens_long_s(self):
        from service.adapters.ha_profiles import HARecoveryProfile
        for normal in (10, 300, 520, 15420):
            for k in (0, 1, 2, 3, 10, 1000000):
                expected = max(normal, min((2 ** min(k, 20)) * normal, 600))
                self.assertEqual(HARecoveryProfile.backed_off_window(normal, k), expected)

    def test_restart_retains_counter_uses_fresh_origin_then_resets_after_day(self):
        adapter, client, core, clock = cleared_fixture()
        self.suspect(adapter, core)
        original_epoch = client.recovery.value["epoch"]
        # A new process starts with an unrelated monotonic clock and wall jump.
        clock.mono = 7
        clock.wall += 1000000
        other_client = HomeAssistantClient(client.binding, core, clock=clock, budget=client._budget,
            recovery_store=core.recovery_store, observe_recovery=core.observe_recovery, dedicated_user="reference_user")
        other = HomeAssistantAdapter(adapter.config, other_client, clock=clock)
        self.assertEqual(other.snapshot().quarantine.epoch, original_epoch)
        self.assertEqual(other_client.recovery.value["backoff"]["k"], 1)
        self.assertEqual(other_client.recovery.value["backoff"]["last_suspicion_wall"], clock().wall)
        refresh(other)
        self.assertTrue(other.observe().ambiguous)
        clock.advance(2 * client.binding.profile.window)
        refresh(other)
        self.assertFalse(other.observe().ambiguous)
        clock.advance(86400)
        refresh(other)
        self.assertEqual(other_client.recovery.value["backoff"]["k"], 0)

    def test_new_suspicion_supersedes_running_window_and_old_clearance(self):
        adapter, client, core, clock = cleared_fixture()
        # Two different cleared commands may each raise one suspicion.
        off = dict(service="turn_off", body=dict(entity_id=list(client.binding.entities)), outcome="uncertain")
        client.recovery.change(lambda value: value["cleared"]["commands"].append(off))
        self.suspect(adapter, core)
        epoch = adapter.snapshot().quarantine.epoch
        core.availability(0, "off")
        refresh(adapter)
        self.assertEqual(adapter.snapshot().quarantine.epoch, epoch + 1)
        self.assertEqual(client.recovery.value["backoff"]["k"], 2)
        with self.assertRaises(AdapterError):
            client.record_clearance(epoch, {e: (deepcopy(core._states[e]), clock()) for e in client.binding.entities},
                mode="cleared by relaxation")
        self.assertEqual(adapter.snapshot().quarantine.epoch, epoch + 1)
        clock.advance(4 * client.binding.profile.window)
        refresh(adapter)
        self.assertFalse(adapter.observe().ambiguous)
        self.assertEqual(len(client.recovery.value["incidents"]), 2)

    def test_observation_racing_newer_suspicion_cannot_clear_epoch(self):
        adapter, client, core, clock = cleared_fixture()
        self.suspect(adapter, core)
        epoch = adapter.snapshot().quarantine.epoch
        clock.advance(2 * client.binding.profile.window)
        original = client._observe_recovery
        def raced(**kwargs):
            answer = original(**kwargs)
            adapter._quarantine()
            return answer
        client._observe_recovery = raced
        refresh(adapter)
        self.assertTrue(adapter.observe().ambiguous)
        self.assertEqual(adapter.snapshot().quarantine.epoch, epoch + 1)

    def test_incident_and_dispatch_records_are_bounded(self):
        adapter, client, core, clock = cleared_fixture()
        for index in range(40):
            if index:
                uncertain(adapter, client, core, clock, done=True)
                core.availability(0, "off")
                clock.advance(client.binding.profile.window)
                refresh(adapter)
                self.assertFalse(adapter.observe().ambiguous)
            self.suspect(adapter, core)
            clock.advance(600)
            refresh(adapter)
            self.assertFalse(adapter.observe().ambiguous)
        self.assertEqual(client.recovery.value["backoff"]["k"], 40)
        self.assertEqual(len(client.recovery.value["incidents"]), 32)
        self.assertLess(len(json.dumps(client.recovery.value)), 131072)
        self.assertLessEqual(len(adapter.snapshot().dispatches), 128)

    def test_schema_one_migration_including_previously_disabled_journal(self):
        for disabled in (False, True):
            adapter, client, core, clock = cleared_fixture()
            value = deepcopy(core.recovery_store.value)
            value.update(schema=1, disabled=disabled, quarantined=disabled)
            value.pop("backoff")
            value.pop("incidents")
            core.recovery_store.value = value
            restarted = HomeAssistantClient(client.binding, core, clock=clock, budget=client._budget,
                recovery_store=core.recovery_store, observe_recovery=core.observe_recovery, dedicated_user="reference_user")
            self.assertFalse(restarted.recovery.failed)
            self.assertEqual(core.recovery_store.value["schema"], 2)
            self.assertNotIn("disabled", core.recovery_store.value)
            self.assertEqual(restarted.recovery.value["backoff"]["k"], int(disabled))
            other = HomeAssistantAdapter(adapter.config, restarted, clock=clock)
            if disabled:
                self.assertTrue(other.observe().ambiguous)
                clock.advance(2 * client.binding.profile.window)
                refresh(other)
                self.assertFalse(other.observe().ambiguous)

    def test_schema_one_migration_cannot_drop_unknown_cleared_command_fields(self):
        adapter, client, core, clock = cleared_fixture()
        value = deepcopy(core.recovery_store.value)
        value.update(schema=1, disabled=True, quarantined=True)
        value.pop("backoff")
        value.pop("incidents")
        self.assertTrue(value["cleared"]["commands"])
        value["cleared"]["commands"][0]["future_field"] = {"retain": True}
        core.recovery_store.value = deepcopy(value)
        with patch.object(core.recovery_store, "save", wraps=core.recovery_store.save) as save:
            restarted = HomeAssistantClient(client.binding, core, clock=clock, budget=client._budget,
                recovery_store=core.recovery_store, observe_recovery=core.observe_recovery, dedicated_user="reference_user")
        self.assertTrue(restarted.recovery.failed)
        save.assert_not_called()
        self.assertEqual(core.recovery_store.value, value)

    def test_failed_or_invalid_migration_stays_closed_without_replacing_record(self):
        for malformed in (False, True):
            store = MemoryRecoveryStore()
            store.value = dict(schema=1, binding=None, epoch=0, pending={}, disabled=False,
                               cleared=None, quarantined=False)
            if malformed: store.value["unexpected"] = True
            before = deepcopy(store.value)
            store.save = lambda value: (_ for _ in ()).throw(OSError())
            journal = HARecoveryJournal(store, "reference")
            self.assertTrue(journal.failed)
            self.assertEqual(store.value, before)

    def test_running_controller_maps_foreign_none_idle_keeps_history(self):
        from test_api_v3 import fake
        runtime = fake.Runtime()
        self.addCleanup(runtime.close)
        api = runtime.api
        def foreign():
            if api.playbacks["strip"]["running"]:
                api.clear("strip", runtime.clock(), "foreign", "none")
        adapter, client, core, clock = cleared_fixture(ended=[])
        adapter._on_foreign = foreign
        adapter.apply_colours(frame(adapter, dict(hue=120, sat=100)), context=context(adapter))
        api.playbacks["strip"]["running"] = True
        core.state(0, hs_color=[90, 100])  # the old command, outside the new run's intent
        self.suspect(adapter, core)
        self.assertEqual({k: api.playbacks["strip"]["last_end"][k] for k in ("reason", "look")},
                         dict(reason="foreign", look="none"))
        self.assertFalse(api.playbacks["strip"]["running"])
        self.assertEqual(len(core.calls), 2)
        previous = deepcopy(api.playbacks["strip"]["last_end"])
        foreign()
        self.assertEqual(api.playbacks["strip"]["last_end"], previous)


class HarnessTests(unittest.TestCase):
    def test_abort_watchdog_turns_hang_into_failure(self):
        @bounded_abort_tests
        class Hung(unittest.TestCase):
            def test_hung(self): raise AssertionError("child must not run here")
        with patch("ha_test_support.subprocess.run", side_effect=subprocess.TimeoutExpired("test", 15)) as run:
            with self.assertRaisesRegex(AssertionError, "15-second deadline"):
                Hung("test_hung").test_hung()
        self.assertEqual(run.call_args.kwargs["timeout"], 15)

    def test_secret_scanner_exceptions_are_exact_public_tls_fixtures(self):
        path = Path(__file__).resolve().parents[1] / ".github/secret_scanning.yml"
        paths = [line.strip() for line in path.read_text().splitlines() if line.strip().startswith("-")]
        self.assertIn('- "tests/fixtures/ha-test-only/server-key.pem"', paths)
        for entry in paths:
            self.assertRegex(entry, r'^- "tests/fixtures/[a-z0-9-]+-test-only/server-key\.pem"$')


if __name__ == "__main__":
    unittest.main()
