"""Binding shared-rule regressions; synthetic bridge, controlled time, no LAN."""

from copy import deepcopy
import unittest

from service.adapters.base import AdapterConfig, AdapterError
from service.adapters.hue import ClipReply, HueAdapter
from fakes.hue_bridge_fake import make_hue, resource_id
from test_adapter_hue import frame_for
from fakes.hue_calls import call as _call, last_result
from test_adapter_interface import ErrorAssertions


class HueSharedRuleTests(ErrorAssertions, unittest.TestCase):
    def setUp(self):
        self.adapter, self.fake, self.bridge = make_hue()
        self.clock = self.fake.clock
        _call(self.adapter, 'refresh', "health")
        _call(self.adapter, 'refresh', "layout")

    def uncertain(self):
        self.fake.timeout_after_write = True
        self.assertRefused("ambiguous-command", lambda: _call(self.adapter, 'set_power', True, colour={"ct": 370}))
        self.fake.timeout_after_write = False
        self.assertTrue(self.adapter.observe().ambiguous)

    def reconcile(self):
        # Interface v2 requires an explicit epoch for recovery admission.
        _call(self.adapter, 'reconcile')

    def test_http_status_and_malformed_application_replies_do_not_resolve_writes(self):
        for reply in (
                ClipReply(204, None), ClipReply(200, None), ClipReply(200, {"errors": [], "data": []}),
                ClipReply(200, {"errors": "truncated", "data": []}),
                ClipReply(400, None), ClipReply(429, None, 0),
                ClipReply(503, {"errors": [{"description": "synthetic intermediary"}], "data": []})):
            with self.subTest(status=reply.status, body=reply.body):
                adapter, fake, _ = make_hue()
                _call(adapter, 'refresh', "health")
                fake.write_reply = reply
                self.assertRefused("ambiguous-command", lambda: _call(adapter, 'set_power', True))
                self.assertTrue(adapter.observe().ambiguous)
                self.assertIsNone(adapter.read_frame()["frame"])

    def test_resource_acknowledgement_must_match_the_dispatched_member(self):
        self.fake.write_reply = ClipReply(200, {"errors": [], "data": [
            {"rid": resource_id(999), "rtype": "light"}]})
        self.assertRefused("ambiguous-command", lambda: _call(self.adapter, 'set_power', True))
        self.assertTrue(self.adapter.observe().ambiguous)

    def test_interface_reports_local_refusal_without_inventing_uncertainty(self):
        with self.bridge._io_lock:
            with self.assertRaises(AdapterError) as caught:
                _call(self.adapter, 'set_power', True)
        outcome = getattr(caught.exception, "dispatch", None)
        self.assertIsNotNone(outcome, "controller needs an explicit dispatch class")
        self.assertEqual(outcome.outcome, "not-sent")
        self.assertEqual(outcome.uncertain, 0)
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertEqual(self.fake.commands, [])

    def test_batch_accounts_for_accepted_then_definitely_rejected_components(self):
        def replies(identity):
            if identity == self.adapter.binding.elements[0].light:
                return ClipReply(200, {"errors": [], "data": [{"rid": identity, "rtype": "light"}]})
            return ClipReply(400, {"errors": [{"description": "synthetic refusal"}], "data": []})
        self.fake.write_reply = replies
        with self.assertRaises(AdapterError) as caught:
            _call(self.adapter, 'set_power', True)
        outcome = getattr(caught.exception, "dispatch", None)
        self.assertIsNotNone(outcome)
        self.assertEqual((outcome.outcome, outcome.accepted, outcome.rejected), ("known-partial", 1, 1))
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_batch_keeps_accounting_for_already_sent_uncertain_work(self):
        def timeout(method, path):
            if method == "PUT" and len(self.fake.commands) == 1:
                self.fake.timeout_after_write = True
        self.fake.after_request = timeout
        with self.assertRaises(AdapterError) as caught:
            _call(self.adapter, 'set_power', True)
        outcome = getattr(caught.exception, "dispatch", None)
        self.assertIsNotNone(outcome)
        self.assertEqual((outcome.outcome, outcome.accepted, outcome.uncertain), ("uncertain", 1, 1))
        self.assertTrue(outcome.cancelled)
        self.assertEqual(len(self.fake.commands), 2)

    def test_unknown_warning_is_bounded_partial_evidence_not_complete_acceptance(self):
        self.fake.write_reply = lambda identity: ClipReply(207, {"errors": [
            {"description": "synthetic-private-warning", "url": "synthetic-private-url"}],
            "data": [{"rid": identity, "rtype": "light"}]})
        with self.assertLogs("service.adapters.hue", level="WARNING") as logs:
            with self.assertRaises(AdapterError) as caught:
                _call(self.adapter, 'set_power', True)
        self.assertEqual(caught.exception.word, "device-unreachable")
        self.assertEqual([line.rsplit(":", 1)[-1] for line in logs.output], ["clip-warning-unknown"])
        self.assertNotIn("synthetic-private", str(logs.output))
        self.assertEqual(last_result(self.adapter).outcome, "known-partial")
        self.assertFalse(self.adapter.observe().ambiguous)

    def test_documented_delivery_warning_preserves_acknowledged_acceptance(self):
        self.fake.write_reply = lambda identity: ClipReply(207, {"errors": [
            {"description": "device (light) has communication issues, command (.on.on) may not have effect"}],
            "data": [{"rid": identity, "rtype": "light"}]})
        with self.assertLogs("service.adapters.hue", level="WARNING") as logs:
            _call(self.adapter, 'set_power', True)
        self.assertTrue(all(line.endswith(":clip-delivery-warning") for line in logs.output))
        outcome = last_result(self.adapter)
        self.assertIsNotNone(outcome)
        self.assertEqual((outcome.outcome, outcome.accepted), ("accepted", 3))

    def test_reconciliation_requires_completion_proof_for_the_old_writes(self):
        self.uncertain()
        self.fake.ordering_proven = False
        self.reconcile()
        self.assertTrue(self.adapter.observe().ambiguous)
        self.fake.ordering_proven = True
        self.reconcile()
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_unsupported_ordering_proof_never_clears_quarantine(self):
        self.uncertain()
        self.fake.reconciliation_fence = None
        self.reconcile()
        self.assertTrue(self.adapter.observe().ambiguous)

    def test_reconciliation_requires_complete_control_state_for_every_member(self):
        self.uncertain()
        old = self.fake.resources["light"][1].pop("dimming")
        self.reconcile()
        self.assertTrue(self.adapter.observe().ambiguous)
        self.fake.resources["light"][1]["dimming"] = old
        self.reconcile()
        self.assertFalse(self.adapter.observe().ambiguous)

    def test_reconciliation_records_observed_result_even_when_intent_differs(self):
        self.uncertain()
        self.fake.resources["light"][0]["on"]["on"] = False
        self.fake.ordering_proven = False
        self.reconcile()
        self.assertTrue(self.adapter.observe().ambiguous)
        self.fake.ordering_proven = True
        self.reconcile()
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertFalse(self.adapter.observed_state[0]["on"])
        self.assertEqual(self.fake.frames, [])

    def test_reconciliation_epoch_is_independent_of_cancelled_playback_generation(self):
        self.uncertain()
        def cancel_playback(method, path):
            if path.endswith("/light"):
                self.bridge._cancel(self.adapter)  # no new uncertainty
        self.fake.after_request = cancel_playback
        self.reconcile()
        self.assertFalse(self.adapter.observe().ambiguous)

    def test_observed_xy_mode_can_reconcile_an_uncertain_ct_intent(self):
        self.uncertain()
        self.fake.resources["light"][0]["color_temperature"] = dict(
            mirek=None, mirek_valid=False, mirek_schema=dict(mirek_minimum=153, mirek_maximum=500))
        self.reconcile()
        self.assertFalse(self.adapter.observe().ambiguous)
        state = self.adapter.observed_state[0]
        self.assertEqual(state.get("colour_mode"), "xy")
        self.assertIn("ct", state)
        self.assertIsNone(state["ct"])

    def test_old_epoch_read_cannot_clear_a_new_uncertainty(self):
        self.uncertain()
        def new_uncertainty(method, path):
            if path.endswith("/light"):
                self.bridge._cancel(self.adapter, ambiguous=True)
        self.fake.after_request = new_uncertainty
        self.reconcile()
        self.assertTrue(self.adapter.observe().ambiguous)
        self.fake.after_request = None
        self.reconcile()
        self.assertFalse(self.adapter.observe().ambiguous)

    def test_route_change_does_not_count_as_reconciliation_or_commit_old_health(self):
        self.uncertain()
        before = self.adapter.observed_state
        self.adapter._is_binding_current = lambda: False
        self.reconcile()
        self.assertTrue(self.adapter.observe().ambiguous)
        self.assertEqual(self.adapter.observed_state, before)
        self.adapter._is_binding_current = lambda: True
        self.fake.ordering_proven = False
        self.reconcile()
        self.assertTrue(self.adapter.observe().ambiguous)

    def test_stream_uncertainty_needs_ownership_and_continuous_events_as_well_as_members(self):
        original = self.fake.send
        def uncertain_send(*args, **kwargs):
            original(*args, **kwargs)
            raise TimeoutError("synthetic stream uncertainty")
        self.fake.send = uncertain_send
        self.assertRefused("ambiguous-command", lambda: _call(self.adapter, 'apply_colours', frame_for(self.adapter)))
        self.fake.send = original
        self.reconcile()
        self.assertTrue(self.adapter.observe().ambiguous, "CLIP light state cannot confirm streamed pixels/ownership")
        self.fake.event(self.bridge, {"id": self.adapter.binding.area,
                                    "type": "entertainment_configuration", "status": "active"})
        colour = self.fake.resources["light"][0].pop("color")
        self.reconcile()
        self.assertTrue(self.adapter.observe().ambiguous)
        self.fake.resources["light"][0]["color"] = colour
        self.reconcile()
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_stop_cancels_local_owned_output_even_when_control_permit_is_busy(self):
        _call(self.adapter, 'apply_colours', frame_for(self.adapter))
        generation, commands = self.adapter._generation, len(self.fake.commands)
        cancelled = []
        self.fake.cancel = lambda area: cancelled.append(True)
        with self.adapter._control_lock:
            self.assertRefused("deadline-exceeded", lambda: _call(self.adapter, 'set_power', True, stop=True))
        self.assertGreater(self.adapter._generation, generation)
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertTrue(cancelled)
        self.assertEqual(len(self.fake.commands), commands)

    def test_completion_proof_must_precede_ownership_observation_too(self):
        original = self.fake.send
        def uncertain_send(*args, **kwargs):
            original(*args, **kwargs)
            raise TimeoutError("synthetic stream uncertainty")
        self.fake.send = uncertain_send
        self.assertRefused("ambiguous-command", lambda: _call(self.adapter, 'apply_colours', frame_for(self.adapter)))
        self.fake.send = original
        self.bridge._events_healthy = True  # injected continuous fake event source
        self.fake.ordering_proven = False
        def complete_after_ownership_read(method, path):
            if path.endswith("/entertainment_configuration"):
                self.fake.ordering_proven = True
        self.fake.after_request = complete_after_ownership_read
        self.reconcile()
        self.assertTrue(self.adapter.observe().ambiguous)
        self.fake.after_request = None
        self.reconcile()
        self.assertFalse(self.adapter.observe().ambiguous)

    def test_stop_cancels_before_an_expired_request_can_refuse_its_look(self):
        _call(self.adapter, 'apply_colours', frame_for(self.adapter))
        generation = self.adapter._generation
        self.assertRefused("deadline-exceeded", lambda: _call(self.adapter, 'set_power', False, deadline=self.clock().mono))
        self.assertGreater(self.adapter._generation, generation)
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_stop_off_never_clears_quarantine_from_a_response_acknowledgement(self):
        self.uncertain()
        before = len(self.fake.commands)
        for on, stop in ((False, False), (True, True)):
            self.assertRefused("ambiguous-command", lambda: _call(self.adapter, 'set_power', on, stop=stop))
        self.assertEqual(len(self.fake.commands), before)
        self.assertTrue(self.adapter.observe().ambiguous)

    def test_guard_failure_is_immediate_without_changing_the_health_timestamp(self):
        _call(self.adapter, 'apply_colours', frame_for(self.adapter))
        health = self.bridge._health
        self.fake.offline = True
        self.assertFalse(self.bridge.refresh_guard())
        self.assertFalse(self.adapter.observe().guard_known)
        self.assertEqual(self.bridge._health, health)
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertFalse(self.adapter.observe().ambiguous)

    def test_layout_failure_does_not_apply_an_offline_debounce_to_health(self):
        original = self.fake.request
        def layout_failure(method, path, *args, **kwargs):
            if path.endswith("/device"):
                raise AdapterError("device-unreachable")
            return original(method, path, *args, **kwargs)
        health = self.adapter.observe().direct_health
        self.fake.request = layout_failure
        for _ in range(3):
            _call(self.adapter, 'refresh', "layout")
        self.assertEqual(self.adapter.observe().direct_health, health)
        self.assertEqual(self.adapter.read_layout().status, "stale")

    def test_health_failure_has_no_unagreed_two_failure_delay(self):
        original = self.fake.request
        def health_failure(method, path, *args, **kwargs):
            if path.endswith("/light"):
                raise AdapterError("device-unreachable")
            return original(method, path, *args, **kwargs)
        self.fake.request = health_failure
        _call(self.adapter, 'refresh', "health")
        self.assertFalse(self.adapter.truth().reachable)
        self.assertIsNone(self.adapter.observe().direct_health)

    def test_missing_member_is_immediate_unavailability_without_command_ambiguity(self):
        self.fake.resources["light"].pop()
        _call(self.adapter, 'refresh', "current")
        self.assertFalse(self.adapter.truth().reachable)
        self.assertFalse(self.adapter.observe().ambiguous)

    def test_rejected_authority_never_renews_successful_health(self):
        health, bridge_health = self.adapter.observe().direct_health, self.bridge._health
        self.clock.advance(1)
        self.fake.unauthorized = True
        _call(self.adapter, 'refresh', "health")
        self.assertFalse(self.adapter.pairing_status())
        self.assertEqual(self.bridge._health, bridge_health)
        self.assertEqual(self.adapter.observe().direct_health, health)

    def test_local_missing_authority_revokes_prior_validation_before_any_write(self):
        def missing(*args, **kwargs):
            raise AdapterError("not-paired")  # configured store reports no key before send
        self.fake.request = missing
        _call(self.adapter, 'refresh', "health")
        self.assertFalse(self.adapter.pairing_status())
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertEqual(self.fake.commands, [])

    def test_two_second_guard_budget_is_shared_across_the_complete_request(self):
        original = self.fake.request
        def slow_guard(method, path, *args, **kwargs):
            if path.endswith("/entertainment_configuration"):
                timeout = kwargs["timeout"]
                self.clock.advance(min(.55, timeout))
                if timeout <= .55:
                    raise AdapterError("device-unreachable")
            return original(method, path, *args, **kwargs)
        self.fake.request = slow_guard
        arrival = self.clock().mono
        self.assertRefused("deadline-exceeded", lambda: _call(self.adapter, 'set_power', True))
        self.assertLess(self.clock().mono - arrival, 3)
        self.assertLess(len(self.fake.commands), 3)
        self.assertFalse(self.adapter.observe().ambiguous)

    def test_expiry_during_frame_serialization_fences_late_acceptance(self):
        original = self.adapter._snapshot
        def serialize(*args, **kwargs):
            result = original(*args, **kwargs)
            if not kwargs.get("reserve", False):
                self.clock.advance(3)
            return result
        self.adapter._snapshot = serialize
        self.assertRefused("deadline-exceeded", lambda: _call(self.adapter, 'apply_colours', frame_for(self.adapter)))
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertFalse(self.adapter.observe().ambiguous)

    def test_nonpreemptible_writes_are_bounded_and_do_not_steal_observation_capacity(self):
        original = self.fake.request
        timeouts = []
        def capture(method, path, *args, **kwargs):
            if method == "PUT":
                timeouts.append(kwargs["timeout"])
            return original(method, path, *args, **kwargs)
        self.fake.request = capture
        _call(self.adapter, 'set_power', True)
        self.assertTrue(timeouts)
        self.assertLessEqual(max(timeouts), 1)
        # A skipped current observation reserves the next opportunity. Guard
        # success cannot steal its capacity and renew its health by implication.
        with self.bridge._io_lock:
            self.assertRefused("deadline-exceeded", lambda: self.bridge._read("light", self.clock().mono + 2))
        reads = []
        self.fake.before_request = lambda method, path: reads.append((method, path))
        _call(self.adapter, 'set_power', True)
        first_write = next(i for i, (method, _) in enumerate(reads) if method == "PUT")
        self.assertTrue(any(path.endswith("/light") for _, path in reads[:first_write]))
        self.assertNotIn("current", self.bridge._pending_observations)

    def test_controller_cancellation_is_explicit_and_never_under_cache_lock(self):
        outcomes, locked = [], []
        self.adapter._on_cancel = lambda outcome: (outcomes.append(outcome), locked.append(self.bridge._lock._is_owned()))
        self.uncertain()
        self.assertTrue(outcomes, "controller cancellation must not be encoded only in an error word")
        self.assertFalse(any(locked))
        self.assertTrue(outcomes[-1].cancelled)
        self.assertEqual(outcomes[-1].outcome, "uncertain")

    def test_binding_fence_is_revalidated_before_dispatch(self):
        self.adapter._is_binding_current = lambda: False
        self.assertRefused("sync-unknown", lambda: _call(self.adapter, 'set_power', True))
        self.assertEqual(self.fake.commands, [])

    def test_safety_words_precede_ambiguity_even_when_uncertainty_and_takeover_race(self):
        def takeover(method, path):
            if method == "PUT":
                self.fake.external(2)
                self.fake.event(self.bridge, self.fake.area(2))
                raise TimeoutError("synthetic ambiguous completion")
        self.fake.after_request = takeover
        self.assertRefused("syncing", lambda: _call(self.adapter, 'set_power', True))
        self.assertTrue(self.adapter.observe().ambiguous)
        self.assertEqual(self.adapter.truth().connection["blocked"], "syncing")

    def test_stop_deadline_includes_cancellation_work_from_method_entry(self):
        self.adapter._on_cancel = lambda outcome: self.clock.advance(3)
        self.assertRefused("deadline-exceeded", lambda: _call(self.adapter, 'set_power', False))
        self.assertEqual(self.fake.commands, [])

    def test_observation_completion_cannot_overwrite_a_newer_write(self):
        for light in self.fake.resources["light"]:
            light["on"]["on"] = False
        self.reconcile()
        for light in self.fake.resources["light"]:
            light["on"]["on"] = True
        original = self.adapter._record_support
        def newer_write(lights, **kwargs):
            self.adapter._record_support = original  # one controlled completion race
            _call(self.adapter, 'set_power', False)
            self.adapter._observe_lights(self.clock().mono + 3, tickets={})
            return original(lights, **kwargs)
        self.adapter._record_support = newer_write
        self.reconcile()
        self.assertEqual(len(self.fake.commands), 3)
        self.assertTrue(all(not state["on"] for state in self.adapter.observed_state))

    def test_collection_read_invalidates_only_the_missing_members_area(self):
        binding = self.fake.add_disjoint_area()
        second = HueAdapter(AdapterConfig("second-area", "hue"), bridge=self.bridge, binding=binding)
        _call(second, 'refresh', "health")
        missing = {e.light for e in binding.elements}
        self.fake.resources["light"] = [item for item in self.fake.resources["light"] if item["id"] not in missing]
        self.reconcile()
        self.assertFalse(second.truth().reachable)
        self.assertTrue(self.adapter.truth().reachable)

    def test_local_refusals_never_extend_successful_health_or_layout_freshness(self):
        before = deepcopy(self.adapter.read_layout())
        health = self.adapter.observe().direct_health
        with self.bridge._io_lock:
            for _ in range(4):
                for surface in ("health", "layout", "current"):
                    _call(self.adapter, 'refresh', surface)
                self.clock.advance(10)
        self.assertEqual(self.adapter.observe().direct_health, health)
        self.assertFalse(self.adapter.truth().reachable)
        self.assertEqual(self.adapter.read_layout(), before)


if __name__ == "__main__":
    unittest.main()
