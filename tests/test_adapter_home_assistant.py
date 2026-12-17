"""HA closed-call, wire, ownership and reusable v3 conformance tests.

All protocol peers are injected or literal loopback. Authorities are generated
inside temporary fake storage, never production files or fixture credentials.
"""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import replace
import io
import errno
import json
import os
from pathlib import Path
import socket
import struct
import tempfile
import traceback
import unittest
from unittest.mock import patch

from service.adapters.base import (
    Adapter, AdapterConfig, AdapterError, ColourFrame, PlaySettings, Sample,
)
from service.adapters.home_assistant import (
    HABinding, HABudget, HAClient, HAHTTPTransport, HomeAssistantAdapter,
    HomeAssistantClient, _WebSocket, _json,
)
from service.adapters.memory import ManualClock
from fakes.ha_fake import FakeHA, FakeHAServer, ImmediateBudget
from test_adapter_interface import AdapterConformance
from ha_test_support import HAErrorAssertions as ErrorAssertions, call as ha_call, returned, components


def fixture(clock=None, *, adapter="wled", listed_only=False, count=1, guard=None,
            verified=True, reviewed=True, budget=None, core=None, **kwargs):
    clock = clock or ManualClock()
    if adapter == "pendant":
        count = 2
    entities = tuple(f"light.reference_{i}" for i in range(count))
    if adapter == "hue" and guard is None:
        guard = "binary_sensor.reference_guard"
    core = core or FakeHA(entities, guard)
    core.clock = clock
    binding = HABinding(entities, reviewed, guard, verified, profile=core.profile)
    client = HomeAssistantClient(binding, core, light="pendant" if adapter == "pendant" else "reference",
        clock=clock, budget=budget or ImmediateBudget(), recovery_store=core.recovery_store,
        observe_recovery=core.observe_recovery, dedicated_user="reference_user")
    config = AdapterConfig("pendant" if adapter == "pendant" else "reference", adapter,
                           "home-assistant", listed_only=listed_only)
    instance = HomeAssistantAdapter(config, client, clock=clock, hue_guard=core if verified else None, **kwargs)
    return instance, client, core, clock


def frame(adapter, *, colours=None):
    colours = colours or [dict(hue=90, sat=100)] * len(adapter.client.binding.entities)
    return ColourFrame(.125, PlaySettings(), tuple(Sample(f"entity:{i}", colour) for i, colour in enumerate(colours)))


def _conformance(kind):
    class Case(AdapterConformance, unittest.TestCase):
        @staticmethod
        def make_adapter(clock, listed_only):
            adapter, client, core, _ = fixture(clock, adapter=kind, listed_only=listed_only)
            # Value-free fixture capture; no production transport instrumentation.
            adapter.events = core.calls
            return adapter
    Case.__name__ = "HAConformance_" + kind.replace("-", "_")
    return Case


for _kind in ("pendant", "hue", "nanoleaf", "lametric-sky", "wled"):
    _case = _conformance(_kind)
    globals()[_case.__name__] = _case
del _case


class BindingAndCallTests(ErrorAssertions, unittest.TestCase):
    def setUp(self):
        self.adapter, self.client, self.core, self.clock = fixture()
        ha_call(self.adapter, 'refresh', "health")

    def test_favourite_hue_wrap_keeps_one_decimal_in_ha_commands(self):
        for hue, expected in ((411.4, 51.4), (719.9, 359.9), (360, 0), (720, 0), (359.99, 0)):
            with self.subTest(hue=hue):
                ha_call(self.adapter, 'set_power', True, colour=dict(hue=hue, sat=83.125))
                self.assertEqual(self.core.calls[-1].fields["hs_color"], [expected, 83.125])

    def test_inert_protocol_and_complete_reviewed_binding(self):
        adapter, client, core, _ = fixture()
        self.assertIsInstance(client, HAClient)
        self.assertIsInstance(adapter, Adapter)
        self.assertFalse(client.authorized)
        self.assertEqual((core.calls, core.reads, core.auth_attempts), ([], [], 0))
        for binding in (HABinding(), HABinding(("light.reference_0",)),
                        HABinding(("light.reference_0",), True, protected=("light.reference_0",))):
            client = HomeAssistantClient(binding, core)
            adapter = HomeAssistantAdapter(AdapterConfig("reference", "wled", "home-assistant"), client)
            self.assertFalse(adapter.truth().connection["ha_bound"])
            self.assertRefused("ha-unbound", lambda: ha_call(adapter, 'pairing_start'))
            ha_call(adapter, 'refresh', "health")
        self.assertEqual(core.reads, [])
        for entities in (("*",), ("light.reference", "light.reference"), ("light.reference/other",),
                         tuple(f"light.reference_{i}" for i in range(5))):
            self.assertRefused("bad-request", lambda: HABinding(entities, True))
        single = HomeAssistantClient(HABinding(("light.reference_0",), True), core)
        pendant = HomeAssistantAdapter(AdapterConfig("pendant", "pendant", "home-assistant"), single)
        self.assertRefused("ha-unbound", lambda: ha_call(pendant, 'pairing_start'))

    def test_closed_endpoints_and_selector_fields_before_io(self):
        before = len(self.core.reads)
        for method, path, body in (
            ("GET", "/api/states", None), ("POST", "/api/states/light.reference_0", {}),
            ("GET", "/api/config", None), ("POST", "/api/services/script/turn_on", {}),
            ("POST", "/api/websocket", {"type": "call_service"}),
            ("GET", "/api/states/light.unbound", None), ("GET", "/api/?query=all", None),
            ("GET", "/api/states/light.reference_0/../other", None),
        ):
            self.assertRefused("unsupported", lambda: self.client.request(method, path, body))
        for body in (
            {}, {"entity_id": []}, {"entity_id": "light.reference_0"}, {"entity_id": ["all"]},
            {"entity_id": ["light.reference_0", "light.reference_0"]},
            {"entity_id": ["light.reference_0"], "area_id": "reference"},
            {"entity_id": ["light.reference_0"], "device_id": "reference"},
            {"entity_id": ["light.reference_0"], "hs_color": [0, 100], "effect": "Reference"},
            {"entity_id": ["light.reference_0"], "brightness_pct": True},
            {"entity_id": ["light.reference_0"], "rgb_color": [1.5, 0, 0]},
            {"entity_id": ["light.reference_0"], "hs_color": [360, 100]},
            {"entity_id": ["light.reference_0"], "transition": float("nan")},
        ):
            self.assertRefused("bad-request", lambda: self.client.request("POST", "/api/services/light/turn_on", body))
        self.assertEqual(len(self.core.reads), before)
        self.assertEqual(self.core.calls, [])

    def test_fake_independently_rejects_forbidden_calls_and_ws_wildcards(self):
        for method, path, body in (("GET", "/api/states", None),
            ("POST", "/api/services/script/turn_on", {}), ("POST", "/api/states/light.reference_0", {}),
            ("POST", "/api/services/light/turn_on", dict(entity_id=["all"])),
            ("POST", "/api/services/light/turn_on", dict(entity_id=["light.reference_0"], area_id="reference"))):
            self.assertIn(self.core.http(method, path, body, 1).status, (400, 404))
        for command in (dict(id=1, type="call_service", domain="light", service="turn_on"),
                        dict(id=2, type="subscribe_events", event_type="state_changed"),
                        dict(id=3, type="subscribe_trigger", trigger=dict(platform="state", entity_id=["*"])),
                        dict(id=4, type="unsubscribe_events", subscription=999)):
            self.assertFalse(self.core._ws_command(command)["success"])
        self.assertEqual(self.core.calls, [])

    def test_response_acceptance_not_readback_and_public_ordinals(self):
        original = deepcopy(self.client._states)
        result = ha_call(self.adapter, 'apply_colours', frame(self.adapter))
        self.assertEqual(self.client._states, original)  # acknowledgement is not an observation
        self.assertIn("context", self.core._states["light.reference_0"])
        self.assertEqual(result["sent"]["confirmation"], "response")
        self.assertEqual(self.core.calls[0].points, ("entity:0",))
        output = json.dumps(dict(truth=self.adapter.truth().connection, frame=result,
                                 effects=self.adapter.read_effects().envelope("reference"))) + repr(self.core.calls)
        self.assertFalse(any(entity in output for entity in self.client.binding.entities))
        self.assertNotIn("attributes", output)
        self.assertEqual(ha_call(self.adapter, 'pairing_start').body(), dict(contract_version=3, paired=True))

    def test_listed_only_all_mutations_and_shared_bound_entities_zero_calls(self):
        for kind in ("pendant", "hue", "nanoleaf", "lametric-sky", "wled"):
            adapter, client, core, _ = fixture(adapter=kind, listed_only=True)
            ha_call(adapter, 'refresh', "health")
            before = len(core.reads)
            for action in (lambda: ha_call(adapter, 'set_power', False), lambda: ha_call(adapter, 'set_power', True),
                           lambda: ha_call(adapter, 'pairing_start'), lambda: ha_call(adapter, 'apply_colours', frame(adapter)),
                           lambda: ha_call(adapter, 'play_effect', "invalid", PlaySettings())):
                self.assertRefused("listed-only", action)
            self.assertEqual(core.calls, [])
            self.assertEqual(len(core.reads), before)
            self.assertEqual(adapter.read_frame()["frame"], None) if kind != "pendant" else None

    def test_fallback_is_explicit_sticky_and_direct_authority_independent(self):
        config = replace(self.adapter.config, mode="direct", fallback=True)
        self.assertRefused("unsupported", lambda: HomeAssistantAdapter(config, self.client, clock=self.clock))
        adapter = HomeAssistantAdapter(config, self.client, clock=self.clock, selected_fallback=True)
        ha_call(adapter, 'refresh', "health")
        truth = adapter.truth()
        self.assertEqual((truth.paired, truth.connection["active"], truth.connection["fallback"]),
                         (True, "home-assistant", True))
        self.assertTrue(truth.connection["direct_paired"])  # configured no-auth WLED
        ha_call(adapter, 'apply_colours', frame(adapter))
        self.assertEqual(adapter.read_frame()["frame"]["sent"]["route"], "home-assistant")

    def test_unauthorized_revokes_outage_preserves_validation(self):
        self.core.offline = True
        ha_call(self.adapter, 'refresh', "health")
        self.assertTrue(self.adapter.pairing_status())
        self.assertFalse(self.adapter.truth().reachable)
        self.core.offline, self.core.unauthorized = False, True
        ha_call(self.adapter, 'refresh', "health")
        self.assertFalse(self.adapter.pairing_status())
        self.assertEqual(self.adapter.truth().state, "needs-secret")
        self.assertRefused("needs-secret", lambda: ha_call(self.adapter, 'pairing_start'))
        self.assertEqual(self.client._states, {})

    def test_pure_reads_and_shared_snapshot_time_do_not_renew_guard(self):
        adapter, _, core, clock = fixture(adapter="hue")
        ha_call(adapter, 'refresh', "health")
        captured = clock()
        before = list(core.reads)
        clock.advance(3)
        self.assertEqual(adapter.truth().connection["blocked"], "sync-unknown")
        self.assertEqual(adapter.truth(at=captured).state, "ready")
        adapter.capabilities(at=captured)
        adapter.read_layout(at=captured)
        adapter.read_effects(at=captured)
        self.assertEqual(core.reads, before)

    def test_unavailable_or_mismatched_entity_does_not_authorize_output(self):
        self.clock.advance(5)
        self.core.availability(0, "unavailable")
        ha_call(self.adapter, 'refresh', "health")
        self.assertTrue(self.adapter.truth().paired)
        self.assertRefused("device-unreachable", lambda: ha_call(self.adapter, 'set_power', False))
        self.core._states["light.reference_0"]["entity_id"] = "light.unbound"
        self.core.availability(0, "on")  # identity alone must kill the route
        self.clock.advance(5)
        ha_call(self.adapter, 'refresh', "health")
        self.assertFalse(self.adapter.truth().reachable)
        self.assertEqual(self.core.calls, [])


class CapabilityAndEffectTests(ErrorAssertions, unittest.TestCase):
    def test_capability_intersection_empty_unsupported_unknown_none(self):
        adapter, client, core, clock = fixture(count=2)
        core.state(0, effect_list=["Common", "First"])
        core.state(1, effect_list=["Common", "Second"])
        ha_call(adapter, 'refresh', "health")
        ha_call(adapter, 'refresh', "effect-list")
        detail = adapter.read_effects()
        self.assertEqual([ref.name for ref in detail.items], ["Common"])
        self.assertEqual(detail.current[0].effect, None)
        core.state(0, effect="Common")
        clock.advance(5)
        ha_call(adapter, 'refresh', "current")
        self.assertEqual((adapter.read_effects().reason, adapter.read_effects().current), ("unknown-current", ()))
        ha_call(adapter, 'play_effect', detail.items[0].id, PlaySettings())
        core.state(0, effect_list=[], effect=None)
        core.state(1, effect_list=[], effect=None)
        clock.advance(5)
        ha_call(adapter, 'refresh', "effect-list")
        self.assertEqual((adapter.read_effects().status, adapter.read_effects().items), ("ready", ()))
        self.assertTrue(adapter.capabilities().effects)
        del core._states["light.reference_1"]["attributes"]["effect_list"]
        clock.advance(5)
        ha_call(adapter, 'refresh', "effect-list")
        self.assertEqual(adapter.read_effects().status, "unsupported")
        self.assertFalse(adapter.capabilities().effects)

    def test_oversize_unsafe_and_unlisted_current(self):
        for values in (["x" * 97], ["\u202eUnsafe"], ["Reference"] * 513, ["Same", "Same"], [None]):
            adapter, _, core, _ = fixture()
            core.state(0, effect_list=values)
            ha_call(adapter, 'refresh', "health")
            ha_call(adapter, 'refresh', "effect-list")
            detail = adapter.read_effects()
            self.assertEqual((detail.status, detail.reason, detail.items), ("unavailable", "size-limit", ()))
            self.assertFalse(adapter.capabilities().effects)
        adapter, _, core, _ = fixture()
        core.state(0, effect="Unlisted")
        ha_call(adapter, 'refresh', "health")
        ha_call(adapter, 'refresh', "effect-list")
        detail = adapter.read_effects()
        self.assertEqual(detail.current[0].effect.name, "Unlisted")
        self.assertRefused("bad-request", lambda: ha_call(adapter, 'play_effect', detail.current[0].effect.id, PlaySettings()))

    def test_escaped_answer_ceiling_and_entity_text_never_published(self):
        values = ['"' * 90 + f"{i:03}" for i in range(512)]
        for selectors in (values, ["Prefix light.reference_0 Suffix"]):
            adapter, _, core, _ = fixture()
            core.state(0, effect_list=selectors)
            ha_call(adapter, 'refresh', "health")
            ha_call(adapter, 'refresh', "effect-list")
            detail = adapter.read_effects()
            self.assertEqual((detail.status, detail.reason, detail.items), ("unavailable", "size-limit", ()))
            public = json.dumps(detail.envelope("reference"))
            self.assertFalse("light.reference_0" in public)

    def test_rgb_ct_fallback_uses_pinned_profile_and_no_native_fade(self):
        adapter, _, core, _ = fixture()
        core.state(0, supported_color_modes=["rgb"])
        ha_call(adapter, 'refresh', "health")
        ha_call(adapter, 'apply_colours', frame(adapter, colours=[dict(ct=370)]))
        # Independent 50-digit Decimal evaluation of the pinned v2 matrix/
        # Planckian profile: 255, 172.9913537306454, 89.24236084343817.
        self.assertEqual(core.calls[-1].fields, dict(brightness_pct=80, rgb_color=[255, 173, 89]))

    def test_hs_rgb_ct_preference_kelvin_bounds_brightness_once(self):
        adapter, _, core, clock = fixture(count=2)
        core.state(0, supported_color_modes=["hs", "rgb", "color_temp"])
        core.state(1, supported_color_modes=["rgb", "color_temp"])
        ha_call(adapter, 'refresh', "health")
        ha_call(adapter, 'apply_colours', frame(adapter))
        self.assertEqual(core.calls[0].fields, dict(brightness_pct=80, hs_color=[90, 100]))
        self.assertEqual(core.calls[1].fields, dict(brightness_pct=80, rgb_color=[128, 255, 0]))
        ha_call(adapter, 'set_power', True, colour=dict(ct=370))
        self.assertEqual(core.calls[-1].points, ("entity:0", "entity:1"))
        self.assertEqual(core.calls[-1].fields["color_temp_kelvin"], 2703)
        self.assertAlmostEqual(core.calls[-1].fields["brightness_pct"], 200/254*100)
        core.state(1, min_color_temp_kelvin=3000)
        clock.advance(5)
        ha_call(adapter, 'refresh', "health")
        before = len(core.calls)
        ha_call(adapter, 'set_power', True, colour=dict(ct=370))
        self.assertEqual(len(core.calls), before + 2)
        self.assertEqual(core.calls[-1].fields["color_temp_kelvin"], 3000)

    def test_no_invented_transition_or_unsupported_fields(self):
        adapter, _, core, _ = fixture()
        core.state(0, supported_features=4)
        ha_call(adapter, 'refresh', "health")
        ha_call(adapter, 'set_power', True, colour=dict(hue=0, sat=100))
        self.assertNotIn("transition", core.calls[-1].fields)
        ha_call(adapter, 'set_power', False)
        self.assertEqual(core.calls[-1].fields, {})
        body = dict(entity_id=["light.reference_0"], transition=2)
        self.assertRefused("unsupported", lambda: adapter.client.request("POST", "/api/services/light/turn_on", body))

    def test_nonpendant_no_spatial_phase_and_pendant_distinct_members(self):
        adapter, _, core, _ = fixture(count=2)
        ha_call(adapter, 'refresh', "health")
        self.assertRefused("bad-request", lambda: ha_call(adapter, 'apply_colours', frame(adapter,
            colours=[dict(hue=0, sat=100), dict(hue=120, sat=100)])))
        self.assertEqual(core.calls, [])
        adapter, _, core, _ = fixture(adapter="pendant")
        ha_call(adapter, 'refresh', "health")
        ha_call(adapter, 'apply_colours', frame(adapter, colours=[dict(hue=0, sat=100), dict(hue=120, sat=100)]))
        self.assertEqual([c.points for c in core.calls], [("entity:0",), ("entity:1",)])
        self.assertRefused("unsupported", adapter.read_frame)


class GuardAndGenerationTests(ErrorAssertions, unittest.TestCase):
    def test_missing_unverified_stale_busy_guard_blocks_every_look(self):
        adapter, client, core, clock = fixture(adapter="hue", verified=False)
        ha_call(adapter, 'refresh', "health")
        self.assertRefused("sync-unknown", lambda: ha_call(adapter, 'set_power', False))
        self.assertFalse(any(read[-1] == "guard" for read in core.reads))
        adapter, client, core, clock = fixture(adapter="hue")
        ha_call(adapter, 'refresh', "health")
        clock.advance(2.0001)
        ha_call(adapter, 'set_power', True)  # idle Start refreshes the approved direct guard
        self.assertEqual(adapter.truth().state, "ready")
        accepted_before_busy = list(core.calls)
        clock.advance(3)
        core._states[client.binding.guard]["state"] = "on"
        ha_call(adapter, 'refresh', "health")
        self.assertEqual(adapter.truth().state, "syncing")
        for action in (lambda: ha_call(adapter, 'set_power', False), lambda: ha_call(adapter, 'set_power', True),
                       lambda: ha_call(adapter, 'apply_colours', frame(adapter)),
                       lambda: ha_call(adapter, 'play_effect', "invalid", PlaySettings())):
            self.assertRefused("syncing", action)
        self.assertEqual(core.calls, accepted_before_busy)

    def test_supplied_guard_time_from_the_future_blocks_every_look(self):
        for ahead in (.001, 3, float("inf")):
            with self.subTest(ahead=ahead):
                adapter, _, core, clock = fixture(adapter="hue")
                ha_call(adapter, 'refresh', "health")
                now = clock()
                supplied = replace(now, mono=now.mono + ahead)
                with patch.object(adapter._hue_guard, "read_guard", lambda **_: (False, supplied, True)):
                    self.assertRefused("sync-unknown", lambda: ha_call(adapter, 'set_power', False))
                self.assertEqual(core.calls, [])

    def test_authoritative_guard_change_between_preflight_and_dispatch(self):
        adapter, client, core, _ = fixture(adapter="hue")
        ha_call(adapter, 'refresh', "health")
        core._states[client.binding.guard]["state"] = "on"
        self.assertRefused("syncing", lambda: ha_call(adapter, 'apply_colours', frame(adapter)))
        self.assertEqual(core.calls, [])

    def test_partial_or_ambiguous_batch_never_publishes_or_retries(self):
        for late in (False, True):
            adapter, _, core, _ = fixture(adapter="pendant")
            ha_call(adapter, 'refresh', "health")
            def after(method, path, body):
                if late:
                    adapter.cancel()
                elif len(core.calls) == 2:
                    raise TimeoutError("synthetic response failure")
            core.after = after
            self.assertRefused("deadline-exceeded" if late else "ambiguous-command", lambda: ha_call(adapter, 'apply_colours', frame(adapter,
                colours=[dict(hue=0, sat=100), dict(hue=120, sat=100)])))
            count = len(core.calls)
            self.assertIsNone(adapter._frame)
            self.assertEqual(adapter.observe().ambiguous, not late)
            if not late:
                self.assertRefused("ambiguous-command", lambda: ha_call(adapter, 'set_power', False))
            else:
                self.assertEqual(returned(adapter).outcome, "known-partial")
                self.assertTrue(returned(adapter).cancelled)
            core.after = None
            ha_call(adapter, 'refresh', "health")
            self.assertEqual(adapter.observe().ambiguous, not late)  # successful health is not reconciliation
            self.assertEqual(len(core.calls), count)

    def test_uncertain_write_preserves_truth_precedence_and_quarantine(self):
        for unexpected in (False, True):
            for known, external, word in ((True, True, "syncing"), (False, False, "sync-unknown"),
                                          (False, True, "syncing"), (True, False, "ambiguous-command")):
                with self.subTest(known=known, external=external, unexpected=unexpected):
                    adapter, _, core, _ = fixture()
                    ha_call(adapter, 'refresh', "health")
                    def observe_then_timeout(method, path, body):
                        adapter.update_guard(known=known, external_sync=external)
                        raise TimeoutError("synthetic uncertain response")
                    core.after = observe_then_timeout
                    quarantine = adapter._quarantine
                    def quarantine_then_fail(**kwargs):
                        quarantine(**kwargs)
                        if unexpected:
                            # A local fault after real quarantine reaches the generic handler.
                            raise RuntimeError("synthetic local completion failure")
                    with patch.object(adapter, '_quarantine', side_effect=quarantine_then_fail):
                        result = ha_call(adapter, 'apply_colours', frame(adapter))
                    snapshot = adapter.snapshot()
                    self.assertEqual(adapter.truth().connection["blocked"], word)
                    self.assertEqual((result.outcome, result.error, result.cancelled, result.components, result.frame),
                                     ("uncertain", word, True, ("uncertain",), None))
                    self.assertGreater(result.quarantine_epoch, 0)
                    self.assertEqual(result.quarantine_epoch, snapshot.quarantine.epoch)
                    self.assertTrue(snapshot.observation.ambiguous)
                    self.assertEqual(tuple(r.outcome for r in snapshot.dispatches), ("uncertain",))
                    self.assertIsNone(adapter.read_frame()["frame"])
                    self.assertEqual(len(core.calls), 1)
                    before = list(core.calls)
                    self.assertEqual(ha_call(adapter, 'set_power', False).error, word)
                    self.assertEqual(core.calls, before)
                    self.assertEqual(adapter.snapshot().quarantine, snapshot.quarantine)

    def test_cancellation_before_send_and_close_fence(self):
        valid = [True]
        adapter, _, core, _ = fixture(is_current=lambda: valid[0])
        ha_call(adapter, 'refresh', "health")
        valid[0] = False
        self.assertRefused("deadline-exceeded", lambda: ha_call(adapter, 'apply_colours', frame(adapter)))
        self.assertEqual(core.calls, [])
        adapter.close()
        self.assertFalse(adapter.truth().reachable)
        self.assertEqual(core.calls, [])
        self.assertFalse(adapter.client.subscribe())
        self.assertRefused("device-unreachable", lambda: adapter.client.request("GET", "/api/"))

    def test_expired_accepted_response_and_cancel_before_publication_stay_accepted(self):
        adapter, _, core, clock = fixture()
        ha_call(adapter, 'refresh', "health")
        core.after = lambda *args: clock.advance(3)
        self.assertRefused("deadline-exceeded", lambda: ha_call(adapter, 'apply_colours', frame(adapter)))
        self.assertIsNone(adapter.read_frame()["frame"])
        self.assertEqual(returned(adapter).outcome, "accepted")
        self.assertTrue(returned(adapter).cancelled)
        self.assertFalse(adapter.observe().ambiguous)
        adapter, _, core, _ = fixture()
        ha_call(adapter, 'refresh', "health")
        dispatch = adapter._dispatch
        def finish_then_cancel(commands):
            current = dispatch(commands)
            adapter.cancel()
            return current
        adapter._dispatch = finish_then_cancel
        self.assertRefused("deadline-exceeded", lambda: ha_call(adapter, 'apply_colours', frame(adapter)))
        self.assertIsNone(adapter.read_frame()["frame"])
        self.assertEqual(returned(adapter).outcome, "accepted")
        self.assertTrue(returned(adapter).cancelled)
        self.assertFalse(adapter.observe().ambiguous)
        self.assertEqual(len(core.calls), 1)

    def test_guard_rechecked_after_rate_wait_before_write(self):
        adapter, client, core, clock = fixture(adapter="hue")
        ha_call(adapter, 'refresh', "health")
        waits = []
        def wait(seconds):
            clock.advance(seconds)
            waits.append(seconds)
            if len(waits) == 1:
                adapter._guard = ("on", clock())  # ordered verified takeover
        budget = HABudget(clock=clock, wait=wait)
        budget.perform(lambda _: None, light="other", controller="other", spacing=.5,
                       deadline=3, is_current=lambda: True)
        client._budget = budget
        self.assertRefused("deadline-exceeded", lambda: ha_call(adapter, 'apply_colours', frame(adapter)))
        self.assertEqual(core.calls, [])
        self.assertEqual(adapter.truth().state, "syncing")

    def test_current_unavailable_clears_health_and_completed_frame(self):
        adapter, _, core, clock = fixture()
        ha_call(adapter, 'refresh', "health")
        ha_call(adapter, 'refresh', "effect-list")
        ha_call(adapter, 'apply_colours', frame(adapter))
        clock.advance(5)
        core.availability(0, "unavailable")
        ha_call(adapter, 'refresh', "current")
        self.assertFalse(adapter.truth().connection["ha_available"])
        self.assertEqual(adapter.truth().state, "offline")
        self.assertIsNone(adapter.read_frame()["frame"])

    def test_obsolete_refresh_failure_cannot_clear_newer_generation(self):
        adapter, _, core, clock = fixture()
        ha_call(adapter, 'refresh', "health")
        newer = frame(adapter)
        clock.advance(5)
        def fail_old(method, path, body):
            core.before = None
            adapter.cancel()
            ha_call(adapter, 'refresh', "health")
            ha_call(adapter, 'apply_colours', newer)
            raise AdapterError("device-unreachable")
        core.before = fail_old
        ha_call(adapter, 'refresh', "health")
        self.assertIsNotNone(adapter.read_frame()["frame"])
        self.assertEqual(adapter.truth().state, "ready")


class WebSocketTests(ErrorAssertions, unittest.TestCase):
    def test_idle_ping_no_fabricated_freshness_or_disconnect(self):
        adapter, client, core, clock = fixture(adapter="hue")
        ha_call(adapter, 'refresh', "health")
        self.assertTrue(client.subscribe())
        observed = adapter._guard[1]
        adapter.poll_events()
        self.assertTrue(client.stream_healthy)
        self.assertTrue(client.ping())
        adapter.poll_events()
        self.assertTrue(client.stream_healthy)
        self.assertEqual(adapter._guard[1], observed)
        clock.advance(2.0001)
        adapter.poll_events()
        self.assertEqual(adapter.truth().connection["blocked"], "sync-unknown")
        self.assertEqual(core.ws_commands[-1], ("ping",))

    def test_light_event_and_stream_loss_end_owned_frame_without_control(self):
        for lost in (False, True):
            ended = []
            adapter, client, core, _ = fixture(on_foreign=lambda: ended.append(True))
            ha_call(adapter, 'refresh', "health")
            client.subscribe()
            ha_call(adapter, 'apply_colours', frame(adapter))
            adapter.poll_events()  # own context-correlated echo preserves playback
            self.assertIsNotNone(adapter.read_frame()["frame"])
            count = len(core.calls)
            if lost:
                core._wire.close()
            else:
                core.emit(0)
            adapter.poll_events()
            self.assertIsNone(adapter.read_frame()["frame"])
            self.assertEqual(ended, [True])
            self.assertEqual(len(core.calls), count)

    def test_explicit_filter_local_filter_membership_and_unsubscribe(self):
        adapter, client, core, _ = fixture(count=2)
        self.assertTrue(client.subscribe())
        self.assertEqual(core.ws_commands, [("subscribe_entities", ("entity:0", "entity:1"))])
        core.emit(entity="light.unbound", unsafe=True)
        self.assertEqual(client.poll_events(), {})
        core.emit(subscription=999, unsafe=True)
        self.assertEqual(client.poll_events(), {})
        core.emit(state=dict(entity_id="light.unbound", state="on", attributes={}), unsafe=True)
        self.assertEqual(client.poll_events(), {})
        self.assertTrue(client.subscribe())
        core.emit(0)
        self.assertEqual(set(client.poll_events()), {"light.reference_0"})
        client.close()
        self.assertEqual(core.ws_commands[-1], ("unsubscribe_events",))
        self.assertEqual(core.violations, 0)

    def test_rejected_filtered_support_rest_only_bad_echo_and_reconnect_bounds(self):
        adapter, client, core, clock = fixture()
        core.filtered_supported = False
        self.assertFalse(client.subscribe())
        self.assertFalse(client.subscribe())
        self.assertEqual(core.auth_attempts, 1)
        ha_call(adapter, 'refresh', "health")
        self.assertEqual(adapter.truth().state, "ready")
        self.assertEqual(core.calls, [])
        adapter, client, core, clock = fixture()
        core.bad_filter = True
        self.assertFalse(client.subscribe())
        self.assertFalse(client.subscribe())
        self.assertEqual(core.auth_attempts, 1)
        clock.advance(1)
        core.bad_filter = False
        self.assertTrue(client.subscribe())
        self.assertEqual(core.auth_attempts, 2)

    def test_guard_events_loss_and_foreign_light_stop_without_repaint(self):
        foreign = []
        adapter, client, core, clock = fixture(adapter="hue", on_foreign=lambda: foreign.append(True))
        ha_call(adapter, 'refresh', "health")
        self.assertTrue(client.subscribe())
        ha_call(adapter, 'apply_colours', frame(adapter))
        adapter.poll_events()  # own echo precedes the takeover event
        before = len(core.calls)
        core.emit(entity=client.binding.guard, state=dict(entity_id=client.binding.guard, state="on", attributes={}))
        adapter.poll_events()
        self.assertEqual(adapter.truth().connection["blocked"], "sync-unknown")
        self.assertIsNone(adapter.read_frame()["frame"])
        self.assertEqual((len(core.calls), foreign), (before, [True]))
        core._wire.close()
        adapter.poll_events()
        self.assertEqual(adapter.truth().connection["blocked"], "sync-unknown")

    def test_real_wire_auth_subscribe_event_and_rest_closed_table(self):
        self._wire_roundtrip(socketpairs=False)

    def test_socketpair_wire_auth_subscribe_event_and_rest_closed_table(self):
        self._wire_roundtrip(socketpairs=True)

    def _wire_roundtrip(self, *, socketpairs):
        server = FakeHAServer(FakeHA(("light.reference_0", "light.reference_1")), socketpairs=socketpairs)
        try:
            server.__enter__()
        except PermissionError as exc:
            if socketpairs or os.environ.get("CI") or exc.errno not in (errno.EPERM, errno.EACCES):
                raise
            self.skipTest("sandbox denies TCP loopback bind; socketpair wire suite runs separately")
        try:
            if socketpairs:
                connector = patch("socket.create_connection", side_effect=server.connect)
                connector.start()
            clock = ManualClock()
            client = HomeAssistantClient(HABinding(server.core._entities, True, profile=server.core.profile), server.transport(),
                clock=clock, budget=ImmediateBudget(), recovery_store=server.core.recovery_store,
                observe_recovery=server.core.observe_recovery, dedicated_user="reference_user")
            adapter = HomeAssistantAdapter(AdapterConfig("reference", "wled", "home-assistant"), client, clock=clock)
            self.addCleanup(client.close)
            self.assertTrue(client.subscribe())
            server.core.emit(1)
            self.assertEqual(set(client.poll_events()), {"light.reference_1"})
            output = io.StringIO()
            with patch("http.client.HTTPConnection.debuglevel", 1), redirect_stdout(output):
                ha_call(adapter, 'refresh', "health")
                self.assertEqual(adapter.truth().state, "ready")
                ha_call(adapter, 'apply_colours', frame(adapter))
            self.assertEqual(output.getvalue(), "")
            self.assertEqual(server.core.calls[-1].points, ("entity:0", "entity:1"))
            self.assertEqual(server.core.violations, 0)
            client.close()
        finally:
            if socketpairs:
                connector.stop()
            server.__exit__(None, None, None)

    def test_wire_auth_rejection_no_secret_in_output(self):
        self._auth_rejection(socketpairs=False)

    def test_socketpair_auth_rejection_no_secret_in_output(self):
        self._auth_rejection(socketpairs=True)

    def _auth_rejection(self, *, socketpairs):
        output = io.StringIO()
        server = FakeHAServer(socketpairs=socketpairs)
        try:
            server.__enter__()
        except PermissionError as exc:
            if socketpairs or os.environ.get("CI") or exc.errno not in (errno.EPERM, errno.EACCES):
                raise
            self.skipTest("sandbox denies TCP loopback bind; socketpair auth suite runs separately")
        try:
            if socketpairs:
                connector = patch("socket.create_connection", side_effect=server.connect)
                connector.start()
            server.core.unauthorized = True
            client = HomeAssistantClient(HABinding(server.core._entities, True, profile=server.core.profile), server.transport(), recovery_store=server.core.recovery_store,
                observe_recovery=server.core.observe_recovery, dedicated_user="reference_user")
            with redirect_stdout(output), redirect_stderr(output):
                self.assertFalse(client.subscribe())
                self.assertFalse(client.authorized)
                self.assertEqual(server.core.auth_attempts, 1)
        finally:
            if socketpairs:
                connector.stop()
            server.__exit__(None, None, None)
        self.assertEqual(output.getvalue(), "")

    def test_frame_codec_rejects_masked_binary_oversize_and_malformed_json(self):
        for raw in (b"\x81\x80", b"\x82\x00", b"\x81\x7f" + struct.pack("!Q", 1048577),
                    b"\xc1\x00", b"\x81\x02{}" + b"unused"):
            a, b = socket.socketpair()
            try:
                b.sendall(raw)
                wire = _WebSocket(a)
                if raw.startswith(b"\x81\x02"):
                    self.assertEqual(wire.receive(.2), {})
                else:
                    with self.assertRaises(AdapterError):
                        wire.receive(.2)
            finally:
                a.close()
                b.close()
        for raw in ('{"a":1,"a":2}', '{"a":NaN}', '{"a":"\\ud800"}'):
            with self.assertRaises(AdapterError):
                _json(raw)

    def test_wire_fragmentation_keepalive_and_idle_deadline(self):
        a, b = socket.socketpair()
        try:
            wire = _WebSocket(a)
            b.sendall(b'\x01\x05{"a":' + b'\x89\x01x' + b'\x80\x021}')
            self.assertEqual(wire.receive(.2), {"a": 1})
            pong = b.recv(32)
            self.assertEqual((pong[0], pong[1] & 128), (0x8a, 128))
            self.assertIsNone(wire.receive(.001))
            b.sendall(b'\x81\x02{}')
            self.assertEqual(wire.receive(.2), {})
        finally:
            a.close()
            b.close()


class BudgetAndCustodyTests(ErrorAssertions, unittest.TestCase):
    def test_real_budget_complete_four_entity_health_and_single_group_write(self):
        clock = ManualClock()
        budget = HABudget(clock=clock, wait=clock.advance)
        adapter, client, core, _ = fixture(clock, count=4, budget=budget)
        ha_call(adapter, 'refresh', "health")
        self.assertEqual(adapter.truth().state, "ready")
        self.assertEqual(clock().mono, 2.5)
        ha_call(adapter, 'apply_colours', frame(adapter))
        self.assertEqual(core.calls[-1].points, ("entity:0", "entity:1", "entity:2", "entity:3"))
        self.assertEqual(clock().mono, 3)

    def test_poll_floor_deadline_and_nonadvancing_wait_refuse_before_io(self):
        clock, calls = ManualClock(), []
        budget = HABudget(clock=clock, wait=clock.advance)
        budget.perform(lambda _: None, light="a", controller="one", spacing=.5,
                       entity="light.reference_0", deadline=3, is_current=lambda: True)
        self.assertRefused("deadline-exceeded", lambda: budget.perform(lambda _: calls.append(True),
            light="a", controller="one", spacing=.5, entity="light.reference_0", deadline=3, is_current=lambda: True))
        budget.wait = lambda _: None
        self.assertRefused("deadline-exceeded", lambda: budget.perform(lambda _: calls.append(True),
            light="a", controller="one", spacing=.5, deadline=3, is_current=lambda: True))
        self.assertEqual(calls, [])

    def test_shared_rate_spacing_poll_floor_and_underlying_spacing(self):
        clock, starts = ManualClock(), []
        budget = HABudget(clock=clock, wait=clock.advance)
        def call(light, controller, write=False, entity=None, spacing=.5):
            return budget.perform(lambda timeout: starts.append((light, clock().mono)), light=light,
                controller=controller, spacing=spacing, write=write, entity=entity,
                deadline=clock().mono + 10, is_current=lambda: True)
        call("a", "one", True)
        call("b", "two", True)
        call("a", "one", True)
        call("a", "one", entity="light.reference_0")
        call("b", "two", True)
        call("a", "one", entity="light.reference_0")
        self.assertEqual([at for _, at in starts], [0, .5, 1, 1.5, 2, 6.5])
        call("c", "slow", True, spacing=2)
        call("d", "slow", True, spacing=2)
        self.assertGreaterEqual(starts[-1][1] - starts[-2][1], 2)

    def test_rate_wait_rechecks_generation_and_guard_before_handoff(self):
        clock = ManualClock()
        valid, calls = [True], []
        def wait(seconds):
            clock.advance(seconds)
            valid[0] = False
        budget = HABudget(clock=clock, wait=wait)
        budget.perform(lambda _: None, light="a", controller="one", spacing=.5,
                       deadline=3, is_current=lambda: True)
        self.assertRefused("deadline-exceeded", lambda: budget.perform(lambda _: calls.append(True),
            light="a", controller="one", spacing=.5, deadline=3, is_current=lambda: valid[0]))
        self.assertEqual(calls, [])

    def test_throttle_no_write_retry_and_finite_retry_after(self):
        adapter, client, core, clock = fixture()
        ha_call(adapter, 'refresh', "health")
        core.status, core.retry_after = 429, 2
        self.assertRefused("device-unreachable", lambda: ha_call(adapter, 'apply_colours', frame(adapter)))
        core.status = 200
        self.assertRefused("device-unreachable", lambda: ha_call(adapter, 'apply_colours', frame(adapter)))
        self.assertEqual(core.calls, [])
        clock.advance(2)
        ha_call(adapter, 'apply_colours', frame(adapter))
        self.assertEqual(len(core.calls), 1)

    def test_secret_file_custody_and_endpoint_validation(self):
        for endpoint in ("http://192.0.2.1:8123", "http://user:pass@127.0.0.1", "https://example.invalid/?token=x",
                         "https://example.invalid/path", "file:///api/", "https://example.invalid/#fragment"):
            self.assertRefused("bad-request", lambda: HAHTTPTransport(token_file="unused", endpoint=endpoint))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            missing = HAHTTPTransport(token_file=root / "absent")
            self.assertRefused("needs-secret", lambda: missing.http("GET", "/api/", None, .1))
            path = root / "synthetic.token"
            path.write_bytes(os.urandom(24).hex().encode())
            path.chmod(0o644)
            transport = HAHTTPTransport(token_file=path)
            self.assertRefused("needs-secret", lambda: transport.http("GET", "/api/", None, .1))
            link = root / "link.token"
            link.symlink_to(path)
            self.assertRefused("needs-secret", lambda: HAHTTPTransport(token_file=link).http("GET", "/api/", None, .1))
            self.assertRefused("needs-secret", lambda: HAHTTPTransport(token_file=root).http("GET", "/api/", None, .1))

    def test_transport_accepts_readonly_service_owned_credential(self):
        with FakeHAServer(socketpairs=True) as server:
            server.token_file.chmod(0o400)
            self.assertEqual(server.transport().http("GET", "/api/", None, 3).status, 200)
            self.assertEqual(server.core.reads, [("health",)])

    def test_transport_refuses_group_read_and_hard_link_before_connect(self):
        for unsafe in ("group-read", "hard-link"):
            with self.subTest(unsafe=unsafe), FakeHAServer(socketpairs=True) as server:
                if unsafe == "group-read":
                    server.token_file.chmod(0o440)
                else:
                    os.link(server.token_file, server.token_file.parent / "linked.token")
                transport = HAHTTPTransport(token_file=server.token_file,
                    socket_factory=lambda *a, **k: self.fail("unsafe credential reached the network"))
                self.assertRefused("needs-secret", lambda: transport.http("GET", "/api/", None, 3))
                self.assertEqual(server.core.reads, [])

    def test_transport_refuses_root_owned_credential_even_if_readable(self):
        with FakeHAServer(socketpairs=True) as server:
            original = os.fstat
            def root_owned(fd):
                values = list(original(fd))
                values[4] = 0
                return os.stat_result(values)
            transport = HAHTTPTransport(token_file=server.token_file,
                socket_factory=lambda *a, **k: self.fail("root-owned credential reached the network"))
            with patch.object(os, "fstat", side_effect=root_owned), patch.object(os, "getuid", return_value=12345):
                self.assertRefused("needs-secret", lambda: transport.http("GET", "/api/", None, 3))

    def test_raw_transport_exception_redacted_before_formatting(self):
        adapter, client, core, _ = fixture()
        ha_call(adapter, 'refresh', "health")
        private = os.urandom(24).hex()
        def failure(*args):
            raise RuntimeError(private)
        core.before = failure
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            try:
                ha_call(adapter, 'apply_colours', frame(adapter))
            except AdapterError as exc:
                formatted = "".join(traceback.format_exception(exc))
                self.assertEqual(exc.body(), {"error": "ambiguous-command"})
                self.assertFalse(private in formatted)
        self.assertEqual(output.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
