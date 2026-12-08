"""Sky HA fake/conformance evidence only; never opens sockets or credentials."""

from copy import deepcopy
from dataclasses import asdict, replace
import json
import unittest
from unittest.mock import patch

from service.adapters.base import (
    Adapter, AdapterConfig, AdapterError, ColourFrame, EffectRef, Moment,
    PlaySettings, Sample, canonical_bytes, revision,
)
from service.adapters.lametric_sky_ha import LaMetricSkyHAAdapter
from service.adapters.home_assistant import HABinding, HomeAssistantClient, HTTPReply
from fakes.ha_fake import SYNTHETIC_PROFILE, MemoryRecoveryStore
from fakes.ha_fake import ImmediateBudget
from service.adapters.memory import FakeHACore, ManualClock
from test_adapter_interface import AdapterConformance
from ha_test_support import HAErrorAssertions as ErrorAssertions, call as ha_call, returned, components


ENTITIES = ("light.reference_sky",)


class FixtureHA(FakeHACore):
    """The shared closed core plus native-shaped read and fault fixtures.

    Request paths remain private in-process test assertions. Public capture is
    still the core's ordinal-only HACall; no raw request capture is exported.
    """

    def __init__(self, entities=ENTITIES, *, native=False):
        super().__init__(entities)
        self.native = native
        self.reads = []
        self.failure = None
        self.before = self.after = None
        self.services = None
        if native:
            for state in self._states.values():
                state.update(supported_color_modes=["hs", "color_temp"], supported_features=36)

    def http(self, method, path, body, timeout):
        response = self.request(method, path, body)
        if len(canonical_bytes(response)) > 1048576:
            raise AdapterError("size-limit")
        if method == "GET" and path == "/api/services" and isinstance(response, dict):
            fields = {k: {} for k in ("brightness_pct", "transition", "rgb_color", "color_temp_kelvin", "effect")}
            fields["advanced"] = dict(collapsed=True, fields={"hs_color": {}})
            response = [dict(domain="light", services={service: dict(fields=fields)
                        for service in response.get("light", [])})]
        elif method == "GET" and path.startswith("/api/states/"):
            if not self.native:
                attrs = dict(response)
                state = attrs.pop("state")
                entity = attrs.pop("entity_id", path[12:])
                attrs.setdefault("supported_color_modes", ["hs", "color_temp"])
                attrs.setdefault("supported_features", 36)
                response = dict(entity_id=entity, state=state, attributes=attrs)
            attrs = response["attributes"]
            if "color_temp" in attrs.get("supported_color_modes", []):
                attrs.setdefault("min_color_temp_kelvin", 2000)
                attrs.setdefault("max_color_temp_kelvin", 6535 if self.native else 6536)
            # The fixture exposes authoritative mutations only on explicit reads.
        return HTTPReply(200, response)

    def websocket(self, timeout):
        raise AdapterError("unsupported")

    def request(self, method, path, body=None):
        if self.before:
            callback, self.before = self.before, None
            callback(method, path, body)
        if self.failure:
            raise self.failure
        if method == "GET":
            self.reads.append(path)
        if path == "/api/services" and self.services is not None:
            response = deepcopy(self.services)
        else:
            response = super().request(method, path, body)
        if self.native and method == "GET" and path.startswith("/api/states/"):
            attrs = dict(response)
            state = attrs.pop("state")
            response = dict(entity_id=path[12:], state=state, attributes=attrs)
        if self.after:
            callback, self.after = self.after, None
            callback(method, path, body)
        return response

    def state(self, *, index=0, **attrs):
        entity = self._entities[index]
        state = dict(self._states[entity], **attrs)
        self.emit(entity, state)


def make_adapter(clock=None, listed_only=False, *, ha=None, entities=ENTITIES,
                 authorized=True, mode="home-assistant", is_current=lambda: True):
    clock = clock or ManualClock()
    ha = ha or FixtureHA(entities)
    client = HomeAssistantClient(HABinding(entities, reviewed=True, profile=SYNTHETIC_PROFILE), ha, clock=clock, budget=ImmediateBudget(),
        recovery_store=MemoryRecoveryStore(), observe_recovery=lambda **kwargs: None, dedicated_user="reference_user")
    client.authorized = authorized  # synthetic previously validated fixture authority
    adapter = CapturingSky(
        AdapterConfig("sky", "lametric-sky", mode=mode, listed_only=listed_only),
        ha=client, entities=entities, clock=clock, is_current=is_current)
    return adapter, ha, clock


class CapturingSky(LaMetricSkyHAAdapter):
    """Ordinal-only capture belongs in a fixture, never the production adapter."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.events = []

    def refresh(self, surface, *, context=None):
        if self.config.mode != "direct" and surface != "layout":
            from service.adapters.memory import Capture
            self.events.append(Capture(self.config.light, "read", self.clock().mono))
            # Explicit fixture invalidation; real poll-floor/cache integration is
            # covered separately with HABudget and unmodified production clients.
            self.client._states.clear()
            if getattr(self.client._io, "services", None) is not None:
                self._services_at = None
        return super().refresh(surface, context=context)

    def _complete(self, candidate, current):
        result = super()._complete(candidate, current)
        from service.adapters.memory import Capture
        self.events.append(Capture(self.config.light, "colour", self.clock().mono))
        return result


class SkyHAConformance(AdapterConformance, unittest.TestCase):
    @staticmethod
    def make_adapter(clock, listed_only):
        return make_adapter(clock, listed_only)[0]


class SkyHATests(ErrorAssertions, unittest.TestCase):
    def setUp(self):
        self.adapter, self.ha, self.clock = make_adapter()
        ha_call(self.adapter, 'refresh', "health")

    def effects(self):
        ha_call(self.adapter, 'refresh', "effect-list")
        ha_call(self.adapter, 'refresh', "current")
        return self.adapter.read_effects()

    def frame(self, *, entities=1, colour=None, settings=None):
        return ColourFrame(.125, settings or PlaySettings(), tuple(
            Sample(f"entity:{i}", dict(colour or {"hue": 90, "sat": 100})) for i in range(entities)))

    def test_inert_private_binding_no_direct_key_and_zero_projection_io(self):
        adapter, ha, _ = make_adapter()
        self.assertIsInstance(adapter, Adapter)
        self.assertEqual(ha.reads, [])
        self.assertEqual(ha.calls, [])
        self.assertFalse(adapter.observe().direct_paired)
        self.assertFalse(adapter.truth().reachable)
        ha_call(adapter, 'refresh', "health")
        self.assertEqual(adapter.truth().state, "ready")
        before = (list(ha.reads), list(ha.calls), list(adapter.events))
        for read in (adapter.observe, adapter.truth, adapter.capabilities, adapter.read_effects,
                     adapter.read_frame, adapter.read_layout, adapter.pairing_status):
            read()
        self.assertEqual((ha.reads, ha.calls, adapter.events), before)
        self.assertEqual(ha_call(adapter, 'pairing_start').body(), dict(contract_version=3, paired=True))
        self.assertEqual((ha.reads, ha.calls, adapter.events), before)
        self.assertEqual(set(ha.reads), {"/api/", "/api/services", "/api/states/" + ENTITIES[0]})

    def test_ha_class_never_constructs_the_direct_sky_route(self):
        before = (list(self.ha.calls), list(self.ha.reads))
        self.assertRefused("unsupported", lambda: make_adapter(mode="direct", ha=self.ha))
        self.assertEqual((self.ha.calls, self.ha.reads), before)

    def test_invalid_binding_and_wrong_adapter_fail_before_client_calls(self):
        for entities in (("all",), ("light.*",), ("light.reference",) * 2,
                         tuple(f"light.reference_{i}" for i in range(5)), (1,), [ENTITIES[0]]):
            with self.subTest(binding_type=type(entities).__name__):
                self.assertRefused("bad-request", lambda: make_adapter(ha=self.ha, entities=entities))
        self.assertRefused("bad-request", lambda: LaMetricSkyHAAdapter(
            AdapterConfig("sky", "nanoleaf"), ha=self.ha, entities=ENTITIES))
        self.assertEqual(self.ha.calls, [])

    def test_unbound_and_unvalidated_authority_never_use_health_as_pairing(self):
        for entities, authorized, word in (((), True, "ha-unbound"), (ENTITIES, False, "needs-secret")):
            adapter, ha, _ = make_adapter(entities=entities, ha=FixtureHA(), authorized=authorized)
            self.assertFalse(adapter.pairing_status())
            self.assertRefused(word, lambda: ha_call(adapter, 'pairing_start'))
            self.assertRefused(word, lambda: ha_call(adapter, 'set_power', True))
            self.assertEqual((ha.calls, ha.reads), ([], []))
            ha_call(adapter, 'refresh', "health")
            self.assertEqual(adapter.pairing_status(), bool(entities))

    def test_exact_native_selectors_sorted_ids_acceptance_is_not_current(self):
        self.ha.state(effect_list=[" Reference ", "Aurora \u2603", "Reference"], effect=None)
        detail = self.effects()
        self.assertEqual(detail.status, "ready")
        self.assertEqual([ref.id for ref in detail.items], sorted(ref.id for ref in detail.items))
        self.assertEqual({ref.id for ref in detail.items}, {
            "ha:" + revision(["ha", selector]) for selector in (" Reference ", "Aurora \u2603", "Reference")})
        ref = next(ref for ref in detail.items if ref.name == " Reference ")
        sent = ha_call(self.adapter, 'play_effect', ref.id, PlaySettings(brightness=37))
        self.assertEqual(self.ha.calls[-1].fields, dict(effect=" Reference ", brightness_pct=37))
        self.assertEqual(self.ha.calls[-1].points, ("entity:0",))
        self.assertEqual(sent["samples"], [])
        self.assertEqual(sent["sent"]["confirmation"], "response")
        self.assertIsNone(sent["sent"]["program"])
        ha_call(self.adapter, 'refresh', "current")
        self.assertIsNone(self.adapter.read_effects().current[0].effect)
        before = len(self.ha.calls)
        for value in (" Reference ", asdict(ref), "sky:" + ref.id[3:]):
            self.assertRefused("bad-request", lambda: ha_call(self.adapter, 'play_effect', value, PlaySettings()))
        self.assertEqual(len(self.ha.calls), before)

    def test_native_ha_attributes_and_services_shape(self):
        ha = FixtureHA(native=True)
        fields = {k: {} for k in ("effect", "hs_color", "brightness_pct", "color_temp_kelvin", "transition")}
        ha.services = [dict(domain="light", services=dict(turn_on=dict(fields=fields), turn_off=dict(fields={}))),
                       dict(domain="script", services=dict(turn_on={}))]
        adapter, _, _ = make_adapter(ha=ha)
        ha_call(adapter, 'refresh', "health")
        ha_call(adapter, 'refresh', "effect-list")
        ha_call(adapter, 'refresh', "current")
        self.assertEqual(adapter.truth().state, "ready")
        self.assertEqual(adapter.read_effects().items[0].name, "Reference")
        ha_call(adapter, 'apply_colours', self.frame())
        ha_call(adapter, 'play_effect', adapter.read_effects().items[0].id, PlaySettings())
        self.assertEqual([call.service for call in ha.calls], ["turn_on", "turn_on"])

    def test_multi_entity_intersection_agreement_unknown_and_unlisted_current(self):
        entities = tuple(f"light.reference_{i}" for i in range(4))
        ha = FixtureHA(entities)
        for i in range(4):
            ha.state(index=i, effect_list=["Shared", f"Reference {i}"], effect="Shared")
        adapter, _, _ = make_adapter(ha=ha, entities=entities)
        ha_call(adapter, 'refresh', "health")
        ha_call(adapter, 'refresh', "effect-list")
        self.assertEqual([ref.name for ref in adapter.read_effects().items], ["Shared"])
        self.assertEqual(adapter.read_effects().current[0].scope, "all")
        ha.state(index=1, effect=None)
        ha_call(adapter, 'refresh', "current")
        self.assertEqual((adapter.read_effects().current, adapter.read_effects().reason), ((), "unknown-current"))
        for i in range(4):
            ha.state(index=i, effect="Unlisted")
        ha_call(adapter, 'refresh', "current")
        current = adapter.read_effects().current[0].effect
        self.assertEqual(current.name, "Unlisted")
        self.assertRefused("bad-request", lambda: ha_call(adapter, 'play_effect', current.id, PlaySettings()))
        for i in range(4):
            ha.state(index=i, effect=None)
        ha_call(adapter, 'refresh', "current")
        self.assertEqual(adapter.read_effects().current[0].effect, None)
        del ha._states[entities[0]]["effect"]
        ha_call(adapter, 'refresh', "current")
        self.assertEqual(adapter.read_effects().reason, "unknown-current")

    def test_missing_support_empty_intersection_and_recovery_are_distinct(self):
        detail = self.effects()
        del self.ha._states[ENTITIES[0]]["effect_list"]
        ha_call(self.adapter, 'refresh', "effect-list")
        self.assertEqual((self.adapter.read_effects().status, self.adapter.read_effects().reason),
                         ("unsupported", "not-supported"))
        self.ha.state(effect_list=[])
        ha_call(self.adapter, 'refresh', "effect-list")
        self.assertEqual((self.adapter.read_effects().status, self.adapter.read_effects().items), ("ready", ()))
        self.assertTrue(self.adapter.capabilities().effects)
        self.assertRefused("bad-request", lambda: ha_call(self.adapter, 'play_effect', detail.items[0].id, PlaySettings()))
        self.ha.state(effect_list=["Reference"])
        ha_call(self.adapter, 'refresh', "effect-list")
        ha_call(self.adapter, 'play_effect', detail.items[0].id, PlaySettings())

    def test_current_and_list_clocks_are_independent_and_hash_excludes_time(self):
        first = self.effects()
        self.clock.advance(30)
        self.assertEqual(self.adapter.read_effects().status, "ready")
        self.clock.advance(.0001)
        ha_call(self.adapter, 'refresh', "effect-list")
        self.assertEqual(self.adapter.read_effects().status, "stale")
        self.assertEqual(self.adapter.read_effects().observed_at, first.observed_at)
        ha_call(self.adapter, 'refresh', "current")
        self.assertEqual(self.adapter.read_effects().revision, first.revision)
        self.clock.advance(900)
        ha_call(self.adapter, 'refresh', "health")
        ha_call(self.adapter, 'refresh', "current")
        self.assertEqual(self.adapter.read_effects().status, "ready")
        ha_call(self.adapter, 'play_effect', first.items[0].id, PlaySettings())
        self.clock.advance(.0001)
        ha_call(self.adapter, 'refresh', "current")
        self.assertEqual(self.adapter.read_effects().status, "stale")
        self.assertRefused("cache-stale", lambda: ha_call(self.adapter, 'play_effect', first.items[0].id, PlaySettings()))

    def test_unavailable_state_and_transient_reads_keep_cache_and_authority(self):
        first = self.effects()
        self.ha.state(state="unavailable")
        ha_call(self.adapter, 'refresh', "current")
        detail = self.adapter.read_effects()
        self.assertEqual((detail.status, detail.reason, detail.revision, detail.observed_at),
                         ("stale", "device-unreachable", first.revision, first.observed_at))
        self.assertEqual(self.adapter.truth().state, "offline")
        self.assertTrue(self.adapter.pairing_status())
        self.ha.state(state="on")
        ha_call(self.adapter, 'refresh', "health")
        ha_call(self.adapter, 'refresh', "current")
        self.assertEqual(self.adapter.read_effects().status, "ready")

    def test_definitive_unauthorized_clears_ha_validation_and_never_renews_it(self):
        self.effects()
        self.ha.failure = AdapterError("needs-secret")
        ha_call(self.adapter, 'refresh', "health")
        self.assertEqual(self.adapter.truth().state, "needs-secret")
        self.assertFalse(self.adapter.pairing_status())
        self.ha.failure = None
        before = list(self.ha.reads)
        ha_call(self.adapter, 'refresh', "health")
        self.assertGreater(len(self.ha.reads), len(before))
        self.assertTrue(ha_call(self.adapter, 'pairing_start').paired)  # fresh authority was validated

    def test_unsafe_oversize_or_malformed_effects_fail_closed_and_recover(self):
        for selectors in (["x" * 97], ["\U0001f4a1" * 25], ["\u202eUnsafe"], ["\ud800"],
                          [None], [" "], [str(i) for i in range(513)], "Reference"):
            with self.subTest(selector_type=type(selectors).__name__):
                self.ha.state(effect_list=selectors)
                ha_call(self.adapter, 'refresh', "effect-list")
                detail = self.adapter.read_effects()
                self.assertEqual((detail.status, detail.reason, detail.items), ("unavailable", "size-limit", ()))
                self.assertIsNone(detail.observed_at)
                self.assertIsNone(detail.revision)
                self.assertFalse(self.adapter.capabilities().effects)
                self.assertRefused("unsupported", lambda: ha_call(self.adapter, 'play_effect', "invalid", PlaySettings()))
        self.ha.state(effect_list=["Reference"])
        ha_call(self.adapter, 'refresh', "effect-list")
        self.assertEqual(self.adapter.read_effects().status, "ready")

    def test_effect_catalogue_escaped_wrapper_limit_and_collision_detection(self):
        self.ha.state(effect_list=['"' * 92 + f"{i:04d}" for i in range(512)])
        ha_call(self.adapter, 'refresh', "effect-list")
        self.assertEqual(self.adapter.read_effects().reason, "size-limit")
        self.assertFalse(self.adapter.capabilities().effects)
        self.ha.state(effect_list=["First", "Second"])
        with patch("service.adapters.home_assistant.revision", return_value="0" * 64):
            ha_call(self.adapter, 'refresh', "effect-list")
        self.assertEqual(self.adapter.read_effects().reason, "size-limit")

    def test_four_entities_receive_one_identical_whole_light_command(self):
        entities = tuple(f"light.reference_{i}" for i in range(4))
        adapter, ha, _ = make_adapter(entities=entities)
        ha_call(adapter, 'refresh', "health")
        result = ha_call(adapter, 'apply_colours', self.frame(entities=4, settings=PlaySettings(brightness=37)))
        self.assertEqual(len(ha.calls), 1)
        self.assertEqual(ha.calls[0].fields, dict(hs_color=[90, 100], brightness_pct=37))
        self.assertEqual(ha.calls[0].points, tuple(f"entity:{i}" for i in range(4)))
        self.assertEqual([s["point"] for s in result["samples"]], [f"entity:{i}" for i in range(4)])
        self.assertFalse(adapter.capabilities().spatial)
        self.assertEqual(adapter.read_layout().envelope("sky")["layout"], dict(
            status="unsupported", observed_at=None, revision=None, reason="home-assistant", geometry=None, path=None))

    def test_complete_frame_validation_precedes_dispatch_and_preserves_receipt(self):
        first = ha_call(self.adapter, 'apply_colours', self.frame())
        before = list(self.ha.calls)
        invalid = [replace(self.frame(), phase=1), replace(self.frame(), phase=True),
                   replace(self.frame(), phase=float("nan")), replace(self.frame(), samples=()),
                   replace(self.frame(), samples=(Sample("entity:1", dict(ct=370)),)),
                   replace(self.frame(), samples=(Sample("entity:0", dict(hue=0, sat=100, position=0)),)),
                   replace(self.frame(), samples=(Sample("entity:0", dict(hue=360, sat=100)),)),
                   replace(self.frame(), samples=(Sample("entity:0", dict(hue=.01, sat=100)),)),
                   replace(self.frame(), samples=self.frame().samples * 1801),
                   replace(self.frame(), layout_revision="0" * 64),
                   replace(self.frame(), settings=PlaySettings(brightness=True))]
        for frame in invalid:
            self.assertRefused("bad-request", lambda: ha_call(self.adapter, 'apply_colours', frame))
        self.assertEqual(self.ha.calls, before)
        self.assertEqual(self.adapter.read_frame()["frame"], first)

    def test_extreme_numeric_input_remains_a_fixed_refusal(self):
        self.assertRefused("bad-request", lambda: ha_call(self.adapter, 'apply_colours', replace(self.frame(), phase=10**400)))
        self.assertRefused("bad-request", lambda: ha_call(self.adapter, 'set_power', True, transition=10**400))
        self.assertRefused("bad-request", lambda: ha_call(self.adapter, 'set_power', True, colour=dict(hue=.00001, sat=100)))
        self.assertEqual(self.ha.calls, [])

    def test_ha_rejects_differing_entity_colours_and_order_without_partial_call(self):
        entities = ("light.reference_a", "light.reference_b")
        adapter, ha, _ = make_adapter(entities=entities)
        ha_call(adapter, 'refresh', "health")
        frame = self.frame(entities=2)
        for samples in (frame.samples[::-1], frame.samples * 2,
                        (frame.samples[0], Sample("entity:1", dict(ct=370)))):
            self.assertRefused("bad-request", lambda: ha_call(adapter, 'apply_colours', replace(frame, samples=samples)))
        self.assertEqual(ha.calls, [])

    def test_default_and_off_do_not_depend_on_list_or_layout(self):
        ha_call(self.adapter, 'set_power', True, colour=dict(ct=370))
        self.assertEqual(self.ha.calls[-1].fields,
                         dict(color_temp_kelvin=2703, brightness_pct=200 / 254 * 100, transition=2))
        ha_call(self.adapter, 'set_power', False)
        self.assertEqual(self.ha.calls[-1].service, "turn_off")
        self.assertEqual(self.ha.calls[-1].fields, dict(transition=2))
        ha_call(self.adapter, 'set_power', True, colour=dict(hue=720, sat=70), brightness=1)
        self.assertEqual(self.ha.calls[-1].fields["hs_color"], [0, 70])
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_invalid_safe_look_has_no_side_effect_or_receipt_change(self):
        first = ha_call(self.adapter, 'apply_colours', self.frame())
        before = list(self.ha.calls)
        for fields in (dict(on=1), dict(on=False, brightness=0), dict(on=True, transition=float("inf")),
                       dict(on=False, colour=dict(ct=0)), dict(on=True, colour=dict(hue=0))):
            self.assertRefused("bad-request", lambda: ha_call(self.adapter, 'set_power', **fields))
        self.assertEqual(self.ha.calls, before)
        self.assertEqual(self.adapter.read_frame()["frame"], first)

    def test_native_capability_intersection_omits_unsupported_brightness_and_fades(self):
        ha = FixtureHA(native=True)
        ha.state(supported_color_modes=["onoff"], supported_features=4)
        adapter, _, _ = make_adapter(ha=ha)
        ha_call(adapter, 'refresh', "health")
        self.assertFalse(adapter.capabilities().colour)
        ha_call(adapter, 'set_power', True)
        ha_call(adapter, 'set_power', False)
        ha_call(adapter, 'refresh', "effect-list")
        ha_call(adapter, 'play_effect', adapter.read_effects().items[0].id, PlaySettings())
        self.assertEqual([c.fields for c in ha.calls], [{}, {}, dict(effect="Reference")])
        self.assertRefused("unsupported", lambda: ha_call(adapter, 'apply_colours', self.frame()))

    def test_native_missing_metadata_does_not_infer_colour_or_transition(self):
        ha = FixtureHA(native=True)
        del ha._states[ENTITIES[0]]["supported_color_modes"]
        del ha._states[ENTITIES[0]]["supported_features"]
        adapter, _, _ = make_adapter(ha=ha)
        ha_call(adapter, 'refresh', "health")
        self.assertFalse(adapter.capabilities().colour)
        self.assertRefused("unsupported", lambda: ha_call(adapter, 'set_power', True))
        self.assertEqual(ha.calls, [])

    def test_flat_reference_is_refused_at_the_production_client_boundary(self):
        ha, clock = FakeHACore(ENTITIES), ManualClock()
        self.assertRefused("bad-request", lambda: LaMetricSkyHAAdapter(
            AdapterConfig("sky", "lametric-sky", mode="home-assistant"),
            ha=ha, entities=ENTITIES, clock=clock))
        self.assertEqual(ha.calls, [])

    def test_rgb_fallback_and_ct_profile_apply_brightness_once(self):
        ha = FixtureHA(native=True)
        ha.state(supported_color_modes=["rgb"], supported_features=0)
        adapter, _, _ = make_adapter(ha=ha)
        ha_call(adapter, 'refresh', "health")
        ha_call(adapter, 'apply_colours', self.frame(settings=PlaySettings(brightness=37)))
        self.assertEqual(ha.calls[-1].fields, dict(rgb_color=[128, 255, 0], brightness_pct=37))
        ha_call(adapter, 'set_power', True, colour=dict(ct=370), brightness=254)
        # Independently calculated with 50-place Decimal coefficients and
        # Gaussian elimination of the contract matrix (CT370 endpoint).
        self.assertEqual(ha.calls[-1].fields, dict(rgb_color=[255, 173, 89], brightness_pct=100))
        ha.state(supported_color_modes=["hs"])
        ha_call(adapter, 'refresh', "health")
        ha_call(adapter, 'set_power', True, colour=dict(ct=370), brightness=254)
        self.assertEqual(ha.calls[-1].fields["hs_color"], [30.3, 65.003])

    def test_native_ct_only_refuses_hs_and_service_capability_absence_blocks(self):
        ha = FixtureHA(native=True)
        ha.state(supported_color_modes=["color_temp"])
        adapter, _, _ = make_adapter(ha=ha)
        ha_call(adapter, 'refresh', "health")
        ha_call(adapter, 'set_power', True, colour=dict(ct=153))
        self.assertEqual(ha.calls[-1].fields["color_temp_kelvin"], 6535)  # HA's native default ceiling
        self.assertRefused("unsupported", lambda: ha_call(adapter, 'apply_colours', self.frame()))
        ha.services = {"light": ["turn_on"]}
        ha_call(adapter, 'refresh', "health")
        self.assertEqual(adapter.truth().state, "unsupported")
        self.assertRefused("unsupported", lambda: ha_call(adapter, 'set_power', False))

    def test_ct_limits_use_the_bound_entities_intersection(self):
        entities = ("light.reference_a", "light.reference_b")
        ha = FixtureHA(entities, native=True)
        ha.state(index=0, min_color_temp_kelvin=2500, max_color_temp_kelvin=6000)
        ha.state(index=1, min_color_temp_kelvin=3000, max_color_temp_kelvin=5000)
        adapter, _, _ = make_adapter(ha=ha, entities=entities)
        ha_call(adapter, 'refresh', "health")
        ha_call(adapter, 'set_power', True, colour=dict(ct=500))
        self.assertEqual(ha.calls[-1].fields["color_temp_kelvin"], 3000)
        ha_call(adapter, 'set_power', True, colour=dict(ct=153))
        self.assertEqual(ha.calls[-1].fields["color_temp_kelvin"], 5000)

    def test_failed_list_and_current_observations_recover_independently(self):
        self.effects()
        self.ha.failure = ConnectionError("synthetic failure")
        ha_call(self.adapter, 'refresh', "effect-list")
        self.ha.failure = None
        ha_call(self.adapter, 'refresh', "health")
        ha_call(self.adapter, 'refresh', "current")
        self.assertEqual(self.adapter.read_effects().reason, "device-unreachable")
        ha_call(self.adapter, 'refresh', "effect-list")
        self.assertEqual(self.adapter.read_effects().status, "ready")
        self.ha.failure = ConnectionError("synthetic failure")
        ha_call(self.adapter, 'refresh', "current")
        self.ha.failure = None
        ha_call(self.adapter, 'refresh', "health")
        ha_call(self.adapter, 'refresh', "effect-list")
        self.assertEqual(self.adapter.read_effects().reason, "device-unreachable")
        ha_call(self.adapter, 'refresh', "current")
        self.assertEqual(self.adapter.read_effects().status, "ready")

    def test_unknown_native_mode_never_enables_optional_fields(self):
        ha = FixtureHA(native=True)
        ha.state(supported_color_modes=["unverified"])
        adapter, _, _ = make_adapter(ha=ha)
        ha_call(adapter, 'refresh', "health")
        self.assertEqual(adapter.truth().state, "unsupported")
        self.assertFalse(adapter.capabilities().colour)
        self.assertRefused("unsupported", lambda: ha_call(adapter, 'set_power', True))

    def test_listed_only_wins_over_invalid_inputs_direct_and_external_sync(self):
        for mode in ("home-assistant",):
            adapter, ha, _ = make_adapter(listed_only=True, mode=mode)
            adapter.update_guard(external_sync=True, known=False)
            for surface in ("health", "layout", "effect-list", "current"):
                ha_call(adapter, 'refresh', surface)
            before = list(adapter.events)
            for action in (adapter.pairing_start, lambda: ha_call(adapter, 'set_power', "invalid"),
                           lambda: ha_call(adapter, 'play_effect', {}, None), lambda: ha_call(adapter, 'apply_colours', None)):
                self.assertRefused("listed-only", action)
            self.assertEqual(ha.calls, [])
            self.assertEqual(adapter.events, before)
            self.assertEqual(adapter.capabilities().public(), dict(on_off=False, colour=False,
                             effects=False, spatial=False, brightness=False, pairing="none", transport=None))

    def test_external_owner_and_unknown_guard_block_all_illumination(self):
        self.effects()
        for known, external, word in ((True, True, "syncing"), (False, False, "sync-unknown")):
            self.adapter.update_guard(known=known, external_sync=external)
            for action in (lambda: ha_call(self.adapter, 'set_power', False), lambda: ha_call(self.adapter, 'set_power', True),
                           lambda: ha_call(self.adapter, 'play_effect', self.adapter.read_effects().items[0].id, PlaySettings()),
                           lambda: ha_call(self.adapter, 'apply_colours', self.frame())):
                self.assertRefused(word, action)
        self.assertEqual(self.ha.calls, [])

    def test_canceled_accepted_write_never_publishes_late_frame_or_retry(self):
        ha_call(self.adapter, 'apply_colours', self.frame())
        before = list(self.adapter.events)
        self.ha.after = lambda *args: self.adapter.invalidate()
        self.assertRefused("deadline-exceeded", lambda: ha_call(self.adapter, 'apply_colours', self.frame()))
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertEqual(self.adapter.events, before)
        self.assertEqual(len(self.ha.calls), 2)  # accepted once, never retried
        self.assertEqual(returned(self.adapter).outcome, "accepted")
        self.assertTrue(returned(self.adapter).cancelled)
        self.assertFalse(self.adapter.observe().ambiguous)

    def test_stale_controller_lease_prevents_dispatch_and_refresh_publication(self):
        current = [True]
        adapter, ha, _ = make_adapter(is_current=lambda: current[0])
        ha_call(adapter, 'refresh', "health")
        current[0] = False
        self.assertRefused("deadline-exceeded", lambda: ha_call(adapter, 'apply_colours', self.frame()))
        reads = list(ha.reads)
        ha_call(adapter, 'refresh', "effect-list")
        self.assertEqual(ha.reads, reads)
        self.assertEqual(ha.calls, [])

    def test_timeout_after_acceptance_quarantines_even_after_health_recovery(self):
        self.effects()
        def timeout(*args):
            raise TimeoutError("synthetic transport detail must stay private")
        self.ha.after = timeout
        self.assertRefused("ambiguous-command", lambda: ha_call(self.adapter, 'apply_colours', self.frame()))
        self.assertEqual(len(self.ha.calls), 1)
        self.assertIsNone(self.adapter.read_frame()["frame"])
        ha_call(self.adapter, 'refresh', "health")
        self.assertEqual(self.adapter.truth().connection["blocked"], "ambiguous-command")
        self.assertRefused("ambiguous-command", lambda: ha_call(self.adapter, 'set_power', False))
        self.assertEqual(len(self.ha.calls), 1)

    def test_uncertain_write_preserves_truth_precedence_and_quarantine(self):
        for known, external, word in ((True, True, "syncing"), (False, False, "sync-unknown"),
                                      (False, True, "syncing"), (True, False, "ambiguous-command")):
            with self.subTest(known=known, external=external):
                adapter, ha, _ = make_adapter()
                ha_call(adapter, 'refresh', "health")
                def observe_then_timeout(method, path, body):
                    if method == "POST":
                        adapter.update_guard(known=known, external_sync=external)
                        raise TimeoutError("synthetic uncertain response")
                ha.after = observe_then_timeout
                result = ha_call(adapter, 'apply_colours', self.frame())
                snapshot = adapter.snapshot()
                self.assertEqual(adapter.truth().connection["blocked"], word)
                self.assertEqual((result.outcome, result.error, result.cancelled, result.components, result.frame),
                                 ("uncertain", word, True, ("uncertain",), None))
                self.assertGreater(result.quarantine_epoch, 0)
                self.assertEqual(result.quarantine_epoch, snapshot.quarantine.epoch)
                self.assertTrue(snapshot.observation.ambiguous)
                self.assertEqual(tuple(r.outcome for r in snapshot.dispatches), ("uncertain",))
                self.assertIsNone(adapter.read_frame()["frame"])
                self.assertEqual(len(ha.calls), 1)
                before = list(ha.calls)
                self.assertEqual(ha_call(adapter, 'set_power', False).error, word)
                self.assertEqual(ha.calls, before)
                self.assertEqual(adapter.snapshot().quarantine, snapshot.quarantine)

    def test_total_request_deadline_and_late_accepted_write(self):
        self.ha.after = lambda *args: self.clock.advance(3)
        self.assertRefused("deadline-exceeded", lambda: ha_call(self.adapter, 'set_power', False))
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertEqual(len(self.ha.calls), 1)
        adapter, ha, clock = make_adapter()
        ha.after = lambda *args: clock.advance(10)
        ha_call(adapter, 'refresh', "health")
        self.assertEqual(adapter.truth().state, "offline")
        self.assertEqual(ha.reads, ["/api/"])
        self.assertIsNone(adapter.observe().ha_health)
        self.assertEqual(returned(self.adapter).outcome, "accepted")
        self.assertTrue(returned(self.adapter).cancelled)
        self.assertFalse(self.adapter.observe().ambiguous)

    def test_four_entity_background_refresh_can_obey_one_call_per_second(self):
        entities = tuple(f"light.reference_{i}" for i in range(4))
        clock = ManualClock()
        class SpacedHA(FixtureHA):
            def request(self, method, path, body=None):
                clock.advance(1)  # admission in a stricter shared logical budget
                return super().request(method, path, body)
        ha = SpacedHA(entities)
        adapter, _, _ = make_adapter(clock=clock, ha=ha, entities=entities)
        ha_call(adapter, 'refresh', "health")
        self.assertEqual(clock().mono, 6)
        self.assertEqual(adapter.truth().state, "ready")
        ha_call(adapter, 'refresh', "effect-list")
        ha_call(adapter, 'refresh', "current")
        self.assertEqual(adapter.read_effects().status, "ready")
        self.assertEqual(clock().mono, 14)
        ha_call(adapter, 'apply_colours', self.frame(entities=4))
        self.assertEqual(len(ha.calls), 1)

    def test_one_inflight_request_and_no_reentrant_second_command(self):
        def reenter(*args):
            self.assertRefused("deadline-exceeded", lambda: ha_call(self.adapter, 'set_power', False))
        self.ha.before = reenter
        self.assertRefused("deadline-exceeded", lambda: ha_call(self.adapter, 'apply_colours', self.frame()))
        self.assertEqual(returned(self.adapter).outcome, "accepted")
        self.assertTrue(returned(self.adapter).cancelled)
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertEqual(len(self.ha.calls), 1)

    def test_response_bounds_and_safe_errors_have_no_raw_context(self):
        self.ha.failure = RuntimeError("synthetic private transport detail")
        result = ha_call(self.adapter, 'set_power', False)
        self.assertEqual((result.outcome, result.error), ("uncertain", "ambiguous-command"))
        self.assertNotIn("synthetic private", repr(result))
        self.assertFalse(hasattr(result, "__context__"))
        adapter, ha, _ = make_adapter()
        ha.services = {"light": ["turn_on", "turn_off"], "unused": "x" * 1048576}
        ha_call(adapter, 'refresh', "health")
        self.assertFalse(adapter.truth().reachable)

    def test_malformed_write_acknowledgement_is_ambiguous_never_a_frame(self):
        original = self.ha.request
        def malformed(method, path, body=None):
            response = original(method, path, body)
            return {"accepted": True} if method == "POST" else response
        self.ha.request = malformed
        self.assertRefused("ambiguous-command", lambda: ha_call(self.adapter, 'apply_colours', self.frame()))
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertEqual(len(self.ha.calls), 1)

    def test_mismatched_individual_state_identity_disables_route_before_control(self):
        original = self.ha.request
        def mismatched(method, path, body=None):
            response = original(method, path, body)
            if path.startswith("/api/states/"):
                response["entity_id"] = "light.unbound_reference"
            return response
        self.ha.request = mismatched
        ha_call(self.adapter, 'refresh', "health")
        self.assertEqual(self.adapter.truth().state, "offline")
        self.assertRefused("device-unreachable", lambda: ha_call(self.adapter, 'set_power', False))
        self.assertEqual(self.ha.calls, [])

    def test_external_takeover_during_acceptance_cancels_publication(self):
        self.ha.after = lambda *args: self.adapter.update_guard(external_sync=True)
        self.assertRefused("deadline-exceeded", lambda: ha_call(self.adapter, 'apply_colours', self.frame()))
        self.assertEqual(self.adapter.truth().state, "syncing")
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertEqual(returned(self.adapter).outcome, "accepted")
        self.assertTrue(returned(self.adapter).cancelled)
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertRefused("syncing", lambda: ha_call(self.adapter, 'set_power', False))
        self.assertEqual(len(self.ha.calls), 1)

    def test_public_shapes_and_captures_redact_entities_and_are_detached(self):
        self.effects()
        result = ha_call(self.adapter, 'apply_colours', self.frame())
        sent = dict(result["sent"])
        digest = sent.pop("frame")
        self.assertEqual(digest, revision(dict(sent=sent, samples=result["samples"])))
        public = [asdict(self.adapter.truth()), self.adapter.capabilities().public(),
                  self.adapter.read_effects().envelope("sky"), self.adapter.read_layout().envelope("sky"),
                  self.adapter.read_frame(), [asdict(event) for event in self.adapter.events],
                  [asdict(call) for call in self.ha.calls]]
        rendered = json.dumps(public)
        self.assertEqual([event.operation for event in self.adapter.events], ["read", "read", "read", "colour"])
        self.assertNotIn(ENTITIES[0], rendered)
        self.assertNotIn("/api/", rendered)
        self.assertNotIn("position", json.dumps(result))
        result["samples"].clear()
        self.assertTrue(self.adapter.read_frame()["frame"]["samples"])
        self.assertLessEqual(len(canonical_bytes(self.adapter.read_frame())), 131072)

    def test_captured_projection_time_and_wall_jumps_use_monotonic_freshness(self):
        self.effects()
        captured = self.clock()
        self.clock.wall += 100000
        self.assertEqual(self.adapter.read_effects().status, "ready")
        self.clock.advance(31)
        self.assertEqual(self.adapter.truth(at=captured).state, "ready")
        self.assertEqual(self.adapter.read_effects(at=captured).status, "ready")
        self.assertEqual(self.adapter.truth().state, "offline")


class SharedBudgetFixtureTests(ErrorAssertions, unittest.TestCase):
    def test_shared_injected_budget_covers_reads_and_commands_of_two_logical_lights(self):
        clock = ManualClock()
        entities = ("light.reference_a", "light.reference_b")
        class BudgetHA(FixtureHA):
            def __init__(self):
                super().__init__(entities)
                self.next_global = 0
                self.next_write = 0
                self.starts = []

            def request(self, method, path, body=None):
                ready = max(self.next_global, self.next_write if method == "POST" else 0)
                clock.advance(max(0, ready - clock().mono))
                self.starts.append((method, clock().mono))
                self.next_global = clock().mono + .5
                if method == "POST":
                    self.next_write = clock().mono + 1  # underlying Sky/controller cap
                return super().request(method, path, body)
        ha = BudgetHA()
        adapters = [LaMetricSkyHAAdapter(AdapterConfig(f"sky-{i}", "lametric-sky", mode="home-assistant"),
                    ha=HomeAssistantClient(HABinding((entity,), True, profile=SYNTHETIC_PROFILE), ha, clock=clock, budget=ImmediateBudget(),
        recovery_store=MemoryRecoveryStore(), observe_recovery=lambda **kwargs: None, dedicated_user="reference_user"),
                    clock=clock) for i, entity in enumerate(entities)]
        for adapter in adapters:
            ha_call(adapter, 'refresh', "health")
            ha_call(adapter, 'refresh', "effect-list")
        for adapter in adapters:
            ha_call(adapter, 'play_effect', adapter.read_effects().items[0].id, PlaySettings())
        for (_, first), (_, second) in zip(ha.starts, ha.starts[1:]):
            self.assertGreaterEqual(second - first, .5)
        writes = [at for method, at in ha.starts if method == "POST"]
        self.assertEqual(len(ha.starts), 8)  # 2 * 3 health + 2 writes; list uses cached states
        self.assertEqual(writes, [3, 4])
        self.assertEqual(len(ha.calls), 2)


if __name__ == "__main__":
    unittest.main()
