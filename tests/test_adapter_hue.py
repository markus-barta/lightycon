"""Hue adapter conformance and safety races, exclusively in-process fakes."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import replace
import io
import http.client
import json
import math
import ssl
import threading
import unittest
from unittest.mock import patch

from service.adapters.base import (
    AdapterConfig, AdapterError, ColourFrame, PlaySettings, RouteObservation,
    Sample, canonical_bytes, connection_truth, revision,
)
from service.adapters.hue import (
    ClipReply, HueAdapter, HueBinding, HueBridge, HueElement, HueHTTPS, HUE_ROOT_CA_PEM, _DeadlineReader,
    _BridgeHTTPSConnection, _decode, _rounded, build_layout, tv_path,
)
from service.adapters.memory import ManualClock
from fakes.hue_bridge_fake import HueBridgeFake, HueTLSFake, fixture, make_hue, ref, resource_id
from fakes.hue_calls import call as _call
from test_adapter_interface import AdapterConformance, ErrorAssertions


def frame_for(adapter, *, colour=None):
    layout = adapter.read_layout()
    return ColourFrame(.125, PlaySettings(), tuple(Sample(p["id"], dict(colour or {"hue": 90, "sat": 100}))
                       for p in layout.path["points"]), layout.revision)


class HueConformance(AdapterConformance, unittest.TestCase):
    @staticmethod
    def make_adapter(clock, listed_only):
        adapter, fake, _ = make_hue(clock, listed_only)
        adapter.events = fake.events
        return adapter


class HueTests(ErrorAssertions, unittest.TestCase):
    def setUp(self):
        self.adapter, self.fake, self.bridge = make_hue()
        self.clock = self.fake.clock
        _call(self.adapter, 'refresh', "health")
        _call(self.adapter, 'refresh', "layout")

    def start(self):
        return _call(self.adapter, 'apply_colours', frame_for(self.adapter))

    def test_exact_local_geometry_gradient_and_front_plane(self):
        layout = self.adapter.read_layout()
        geometry, path = layout.geometry, layout.path
        self.assertEqual(set(geometry), {"type", "elements", "channels", "segments", "strip_order"})
        self.assertEqual([c["id"] for c in geometry["channels"]], list(range(6)))
        self.assertEqual([c["members"][0]["index"] for c in geometry["channels"]], [0, 1, 2, 3, 0, 0])
        self.assertEqual([s["start"] for s in geometry["segments"][:4]], [0, 3, 6, 9])
        self.assertEqual(geometry["strip_order"], ["channel:0", "channel:1", "channel:2", "channel:3"])
        self.assertEqual([e["path_role"] for e in geometry["elements"]], ["strip", "bottom", "outer"])
        points = {p["id"]: p for p in path["points"]}
        self.assertEqual([points[f"channel:{i}"]["position"] for i in range(4)], [0, .25, .5, .75])
        self.assertEqual(points["channel:4"]["position"], .875)  # bar projects onto virtual bottom
        self.assertEqual(points["channel:5"]["position"], .625)  # nearest physical right edge
        self.assertEqual(points["channel:5"]["y"], .5)  # native y=depth9 must not affect screen plane
        self.assertEqual(path["aspect"], 1.5)
        self.assertEqual(layout.revision, revision(dict(geometry=geometry, path=path)))
        self.assertFalse(any(resource_id(n) in json.dumps(layout.envelope("area")) for n in (1, 100, 200, 300)))

    def test_strip_distance_projection_and_earliest_tie(self):
        geometry = self.adapter.read_layout().geometry
        # A lamp at the center ties left/top/right. Earliest projection is left.
        geometry["channels"][-1].update(x=.5, y=0, z=-.5)
        points = {p["id"]: p for p in tv_path(geometry)["points"]}
        self.assertEqual(points["channel:5"]["position"], .125)
        # Unequal top edge: perimeter uses distance, not four equal ranks.
        for channel in geometry["channels"]:
            channel["x"] *= 2
        points = {p["id"]: p for p in tv_path(geometry)["points"]}
        self.assertEqual([points[f"channel:{i}"]["position"] for i in range(4)], [0, .1667, .5, .6667])

    def test_geometry_rounds_decimal_ties_even_and_rejects_lost_axis(self):
        self.assertEqual([_rounded(v) for v in (1.23445, 1.23455, -.00001)], [1.2344, 1.2346, 0])
        for channel in self.fake.area()["channels"]:
            channel["position"]["x"] *= .00001
        _call(self.adapter, 'refresh', "layout")
        self.assertEqual((self.adapter.read_layout().status, self.adapter.read_layout().reason),
                         ("unavailable", "invalid-layout"))

    def test_kinds_are_explicit_reviewed_configuration(self):
        binding, resources = fixture()
        kinds = ("spot", "other", "bulb")
        binding = replace(binding, elements=tuple(replace(e, kind=kind) for e, kind in zip(binding.elements, kinds)))
        geometry, _ = build_layout(binding, resources["entertainment_configuration"][0],
                                   {x["id"]: x for x in resources["light"]},
                                   {x["id"]: x for x in resources["entertainment"]},
                                   {x["id"]: x for x in resources["device"]})
        self.assertEqual([e["kind"] for e in geometry["elements"]], list(kinds))

    def test_missing_backbone_and_invalid_membership_never_guessed(self):
        for mutation in ("backbone", "member", "segment", "renderer", "device", "coordinate"):
            with self.subTest(mutation=mutation):
                adapter, fake, _ = make_hue()
                if mutation == "backbone":
                    adapter.binding = replace(adapter.binding, strip_order=(0, 1))
                elif mutation == "member":
                    fake.area()["channels"][0]["members"][0]["service"] = ref("entertainment", 999)
                elif mutation == "segment":
                    fake.resources["entertainment"][0]["segments"]["segments"][1]["start"] = 0
                elif mutation == "renderer":
                    fake.resources["entertainment"][0]["renderer_reference"] = ref("light", 999)
                elif mutation == "device":
                    fake.resources["device"][0]["services"] = []
                else:
                    fake.area()["channels"][0]["position"]["z"] = math.nan
                _call(adapter, 'refresh', "health")
                _call(adapter, 'refresh', "layout")
                self.assertEqual(adapter.read_layout().status, "unavailable")
                self.assertFalse(adapter.capabilities().spatial)
                self.assertEqual(fake.commands, [])

    def test_membership_reassignment_requires_explicit_repair(self):
        channels = self.fake.area()["channels"]
        first = next(c for c in channels if c["channel_id"] == 11)
        second = next(c for c in channels if c["channel_id"] == 3)
        first["members"], second["members"] = second["members"], first["members"]
        _call(self.adapter, 'refresh', "layout")
        detail = self.adapter.read_layout()
        self.assertEqual((detail.status, detail.reason, detail.revision), ("unavailable", "invalid-layout", None))
        self.assertEqual(self.fake.frames, [])

    def test_collection_order_does_not_change_pinned_local_ids_or_hash(self):
        before = self.adapter.read_layout().revision
        for collection in self.fake.resources.values():
            collection.reverse()
        self.fake.area()["channels"].reverse()
        _call(self.adapter, 'refresh', "layout")
        self.assertEqual(self.adapter.read_layout().revision, before)

    def test_vendor_segment_extras_never_enter_closed_public_geometry(self):
        self.fake.resources["entertainment"][0]["segments"]["segments"][0]["vendor_private"] = "synthetic-private"
        _call(self.adapter, 'refresh', "layout")
        geometry = self.adapter.read_layout().geometry
        self.assertTrue(all(set(s) == {"service", "index", "start", "length"} for s in geometry["segments"]))

    def test_complete_maximum_layout_and_segment_limit_never_truncate(self):
        elements, channels, lights, services, devices = [], [], [], [], []
        for i in range(256):
            element = HueElement(65535 - i, "\U0001f4a1" * 32, "strip-segment",
                                 "strip", resource_id(1000 + i),
                                 resource_id(2000 + i), resource_id(3000 + i))
            elements.append(element)
            x, z = (0, -1 + i / 84) if i < 85 else ((i - 85) / 85, 0) if i < 171 else (1, -(i - 171) / 84)
            channels.append(dict(channel_id=i, position=dict(x=1000.1234 + x * 10000,
                                 y=65534.1234, z=-1000.1234 + z * 10000),
                                 members=[dict(service=dict(rtype="entertainment", rid=element.service), index=0)]))
            lights.append(dict(id=element.light, type="light", owner=dict(rtype="device", rid=element.device),
                               on=dict(on=True), color=dict(xy=dict(x=.3, y=.3))))
            services.append(dict(id=element.service, type="entertainment", renderer=True,
                                 owner=dict(rtype="device", rid=element.device),
                                 renderer_reference=dict(rtype="light", rid=element.light),
                                 segments=dict(segments=[dict(start=65534, length=1)])))
            devices.append(dict(id=element.device, type="device", services=[
                dict(rtype="light", rid=element.light), dict(rtype="entertainment", rid=element.service)]))
        area = dict(id=resource_id(10), type="entertainment_configuration", status="inactive", channels=channels)
        fake = HueBridgeFake(self.clock)
        fake.resources = dict(light=lights, device=devices, entertainment=services, entertainment_configuration=[area])
        binding = HueBinding(area["id"], tuple(elements), tuple((i, i) for i in range(256)), tuple(range(256)))
        bridge = HueBridge(fake, clock=self.clock, wait=self.clock.advance, stream=fake)
        adapter = HueAdapter(AdapterConfig("large-area", "hue"), bridge=bridge, binding=binding)
        _call(adapter, 'refresh', "health")
        _call(adapter, 'refresh', "layout")
        detail = adapter.read_layout()
        self.assertEqual(detail.status, "ready")
        self.assertEqual(len(detail.geometry["elements"]), 256)
        self.assertEqual(len(detail.path["points"]), 256)
        self.assertLessEqual(len(canonical_bytes(detail.envelope("large-area"))), 131072)
        # A 257th actual segment table entry is refused, not dropped to fit.
        services[0]["segments"]["segments"].append(dict(start=65535, length=1))
        _call(adapter, 'refresh', "layout")
        detail = adapter.read_layout()
        self.assertEqual((detail.status, detail.reason), ("unavailable", "size-limit"))
        self.assertIsNone(detail.geometry)
        self.assertIsNone(detail.path)
        self.assertFalse(adapter.capabilities().spatial)
        self.assertRefused("layout-size-limit", lambda: _call(adapter, 'apply_colours', ColourFrame(
            0, PlaySettings(), (Sample("channel:0", dict(ct=370)),))))
        self.assertEqual(fake.frames, [])

    def test_layout_failure_stale_and_recovery_without_hash_time_change(self):
        before = self.adapter.read_layout()
        self.fake.offline = True
        _call(self.adapter, 'refresh', "layout")
        after = self.adapter.read_layout()
        self.assertEqual((after.status, after.reason, after.revision), ("stale", "device-unreachable", before.revision))
        self.fake.offline = False
        self.clock.advance(1)
        _call(self.adapter, 'refresh', "layout")
        self.assertEqual(self.adapter.read_layout().revision, before.revision)

    def test_complete_frame_handoff_and_wire_mapping(self):
        result = self.start()
        self.assertEqual(result["sent"]["confirmation"], "handoff")
        self.assertEqual(self.fake.frames[-1].brightness, 80)
        local = [int(s["point"].split(":")[1]) for s in result["samples"]]
        inverse = {local: wire for wire, local in self.adapter.binding.channels}
        self.assertEqual([wire for wire, _ in self.fake.frames[-1].channels], [inverse[i] for i in local])
        result["samples"].clear()
        self.assertTrue(self.adapter.read_frame()["frame"]["samples"])

    def test_complete_validation_before_any_claim_or_network(self):
        valid = frame_for(self.adapter)
        before = len(self.fake.calls)
        for candidate, word in (
                (replace(valid, samples=valid.samples[:-1]), "bad-request"),
                (replace(valid, samples=valid.samples[::-1]), "bad-request"),
                (replace(valid, samples=valid.samples * 301), "bad-request"),
                (replace(valid, samples=(Sample(valid.samples[0].point, dict(hue=.01, sat=100)),)), "bad-request"),
                (replace(valid, layout_revision="0" * 64), "cache-stale")):
            self.assertRefused(word, lambda: _call(self.adapter, 'apply_colours', candidate))
        self.assertEqual(len(self.fake.calls), before)

    def test_production_claim_gate_cannot_be_enabled_by_layout_alone(self):
        adapter, fake, _ = make_hue(reviewed=False)
        _call(adapter, 'refresh', "health")
        _call(adapter, 'refresh', "layout")
        self.assertFalse(adapter.capabilities().spatial)
        before = len(fake.calls)
        self.assertRefused("unsupported", lambda: _call(adapter, 'apply_colours', frame_for(adapter)))
        self.assertEqual(len(fake.calls), before)

    def test_cached_guard_boundary_is_two_seconds_inclusive(self):
        self.clock.advance(self.bridge._guard_at + 2 - self.clock().mono)
        self.assertTrue(self.adapter.observe().guard_known)
        self.clock.advance(.0001)
        self.assertEqual(self.adapter.truth().connection["blocked"], "sync-unknown")
        before = len(self.fake.calls)
        self.assertRefused("sync-unknown", self.start)
        self.assertEqual(len(self.fake.calls), before)

    def test_guard_renewed_after_the_request_time_stays_known(self):
        self.clock.advance(6)
        _call(self.adapter, 'refresh', "health")
        _call(self.adapter, 'refresh', "layout")
        at = self.clock()
        self.clock.advance(6)  # beyond every read floor
        _call(self.adapter, 'refresh', "health")
        self.assertGreater(self.bridge._guard_at, at.mono)
        self.assertEqual(self.adapter.truth(at=at).state, "ready")
        # A newer observation of a foreign owner is just as current.
        self.fake.external(1)
        self.clock.advance(6)
        _call(self.adapter, 'refresh', "health")
        self.assertEqual(self.adapter.truth(at=at).state, "syncing")

    def test_external_sync_in_selected_or_overlap_refuses_every_look(self):
        for number in (1, 2):
            with self.subTest(area=number):
                adapter, fake, _ = make_hue()
                fake.external(number)
                _call(adapter, 'refresh', "health")
                _call(adapter, 'refresh', "layout")
                self.assertEqual(adapter.truth().state, "syncing")
                before = len(fake.calls)
                for action in (lambda: _call(adapter, 'set_power', False), lambda: _call(adapter, 'set_power', True),
                               lambda: _call(adapter, 'apply_colours', frame_for(adapter)),
                               lambda: _call(adapter, 'play_effect', "invalid", PlaySettings())):
                    self.assertRefused("syncing", action)
                self.assertEqual(len(fake.calls), before)
                self.assertEqual(fake.commands, [])

    def test_authoritative_guard_catches_change_after_cached_preflight(self):
        def intervene(method, path):
            if method == "GET" and path.endswith("entertainment_configuration"):
                self.fake.external(2)
        self.fake.before_request = intervene
        self.assertRefused("syncing", self.start)
        self.assertFalse(any(c.kind == "claim" for c in self.fake.calls))

    def test_atomic_claim_race_never_overrides_or_releases_foreign_owner(self):
        self.fake.claim_race = True
        self.assertRefused("syncing", self.start)
        self.assertEqual([c.kind for c in self.fake.calls if c.kind != "read"], ["claim"])
        self.assertFalse(self.fake._owned)
        self.assertEqual(self.adapter.truth().state, "syncing")
        self.assertEqual(self.fake.frames, [])
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_claim_requires_internal_ownership_verification(self):
        self.fake.claim_verifiable = False
        self.assertRefused("syncing", self.start)
        self.assertEqual(self.fake.frames, [])
        self.assertFalse(any(c.kind == "release" for c in self.fake.calls))

    def test_filtered_events_takeover_and_no_automatic_resume(self):
        self.start()
        frame = self.adapter.read_frame()
        self.fake.event(self.bridge, dict(id=resource_id(999), type="light", on=dict(on=False)))
        self.assertEqual(self.adapter.read_frame(), frame)
        self.fake.external()
        self.fake.event(self.bridge, dict(id=self.adapter.binding.area, type="entertainment_configuration",
                                         status="active", active_streamer=ref("auth_v1", 701)))
        self.assertEqual(self.adapter.truth().state, "syncing")
        self.assertIsNone(self.adapter.read_frame()["frame"])
        before = len(self.fake.frames)
        self.fake.idle()
        _call(self.adapter, 'refresh', "health")
        self.assertEqual(self.adapter.truth().state, "ready")
        self.assertEqual(len(self.fake.frames), before)
        self.assertFalse(any(c.kind == "release" for c in self.fake.calls))

    def test_event_loss_cancels_and_requires_an_explicit_new_start(self):
        self.start()
        before = self.adapter.read_frame()
        generation = self.adapter._generation
        self.bridge.event_lost()
        self.assertRefused("sync-unknown", self.start)
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertGreater(self.adapter._generation, generation)
        self.assertIs(self.bridge._leases[self.adapter.binding.area], self.adapter)
        _call(self.adapter, 'refresh', "current")
        self.assertEqual(self.adapter.truth().state, "ready")
        self.assertRefused("deadline-exceeded", self.start)
        self.assertEqual(len(self.fake.frames), 1)
        _call(self.adapter, 'apply_colours', frame_for(self.adapter), start=True)
        self.assertEqual(len(self.fake.frames), 2)
        self.assertFalse(any(c.kind == "release" for c in self.fake.calls))

    def test_event_duplicate_and_sparse_update_do_not_fabricate_freshness(self):
        at = self.bridge._guard_at
        self.fake.event(self.bridge, dict(id=self.adapter.binding.area, type="entertainment_configuration", status="inactive"))
        self.assertEqual(self.bridge._guard_at, at)
        self.bridge.ingest_event("1", [])
        self.assertFalse(self.adapter.observe().guard_known)

    def test_generation_change_during_handoff_never_publishes_partial_frame(self):
        self.fake.before_send = lambda: setattr(self.adapter, "_generation", self.adapter._generation + 1)
        self.assertRefused("deadline-exceeded", self.start)
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertFalse(self.adapter.observe().ambiguous)

    def test_caller_colour_mutation_cannot_change_validated_frame(self):
        frame = frame_for(self.adapter)
        def intervene(method, path):
            for sample in frame.samples:
                sample.colour["hue"] = 999
        self.fake.before_request = intervene
        result = _call(self.adapter, 'apply_colours', frame)
        self.assertTrue(all(s["colour"]["hue"] == 90 for s in result["samples"]))
        self.assertTrue(all(c["hue"] == 90 for _, c in self.fake.frames[-1].channels))

    def test_owned_stream_uses_ordered_events_and_never_exceeds_twenty_hz(self):
        self.start()
        self.fake.event(self.bridge, dict(id=resource_id(999), type="light", on=dict(on=True)))
        before = len([c for c in self.fake.calls if c.kind == "read"])
        for _ in range(4):
            self.clock.advance(.05)
            self.start()
            self.assertRefused("deadline-exceeded", self.start)
        self.assertEqual(len([c for c in self.fake.calls if c.kind == "read"]), before)
        times = [c.at for c in self.fake.calls if c.kind == "stream"]
        self.assertTrue(all(b - a >= .05 - 1e-10 for a, b in zip(times, times[1:])))
        # A healthy socket is not a new successful guard observation.
        self.clock.advance(2)
        self.assertRefused("sync-unknown", self.start)

    def test_controller_cancellation_before_dispatch_has_no_writes(self):
        adapter, fake, _ = make_hue(is_current=lambda: False)
        _call(adapter, 'refresh', "health")
        _call(adapter, 'refresh', "layout")
        self.assertRefused("sync-unknown", lambda: _call(adapter, 'apply_colours', frame_for(adapter)))
        self.assertFalse(any(c.kind in ("claim", "stream", "light") for c in fake.calls))

    def test_takeover_event_during_rate_wait_prevents_pending_light_write(self):
        original_wait = self.bridge._wait
        def wait(seconds):
            original_wait(seconds)
            self.fake.external()
            self.fake.event(self.bridge, dict(id=self.adapter.binding.area, type="entertainment_configuration",
                                             status="active", active_streamer=ref("auth_v1", 701)))
        self.bridge._wait = wait
        with self.assertRaises(AdapterError) as caught:
            _call(self.adapter, 'set_power', False)
        self.assertIn(caught.exception.word, ("syncing", "sync-unknown"))
        self.assertEqual(self.fake.commands, [])

    def test_shared_area_buckets_pairing_job_and_ownership_filter(self):
        second_binding = self.fake.add_disjoint_area()
        second = HueAdapter(AdapterConfig("second-area", "hue"), bridge=self.bridge, binding=second_binding)
        _call(second, 'refresh', "health")
        _call(second, 'refresh', "layout")
        self.assertEqual(second.read_layout().status, "ready")
        rest = [c.at for c in self.fake.calls]
        self.assertTrue(all(b - a >= .125 - 1e-10 for a, b in zip(rest, rest[1:])))
        self.fake.external()
        _call(second, 'refresh', "health")
        self.assertEqual(self.adapter.truth().state, "syncing")
        self.assertEqual(second.truth().state, "ready")
        self.bridge._paired = False
        first = _call(self.adapter, 'pairing_start')
        job = self.bridge._job
        self.assertEqual((first.status, _call(second, 'pairing_start').status), (202, 202))
        self.assertIs(self.bridge._job, job)

    def test_duplicate_outputs_rejected_even_for_listed_only_alias(self):
        self.assertRefused("bad-request", lambda: HueAdapter(AdapterConfig("alias", "hue", listed_only=True),
                                                           bridge=self.bridge, binding=self.fake.binding))

    def test_stop_releases_only_verified_own_lease_then_explicit_lights(self):
        self.start()
        self.clock.advance(2)
        _call(self.adapter, 'refresh', "health")
        _call(self.adapter, 'set_power', True, colour=dict(ct=370))
        self.assertEqual(len(self.fake.commands), 3)
        self.assertEqual([c.element for c in self.fake.commands], [0, 1, 2])
        self.assertTrue(all(c.fields["color_temperature"] == dict(mirek=370) for c in self.fake.commands))
        self.assertTrue(all(c.fields["dimming"] == dict(brightness=78.7402) for c in self.fake.commands))
        self.assertTrue(all(c.fields["dynamics"] == dict(duration=2000) for c in self.fake.commands))
        self.assertEqual(len([c for c in self.fake.calls if c.kind == "release"]), 1)
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_look_independent_of_layout_and_effect_cache(self):
        self.adapter._layout = None
        _call(self.adapter, 'set_power', False)
        self.assertEqual(len(self.fake.commands), 3)
        self.assertTrue(all(c.fields["on"] == dict(on=False) for c in self.fake.commands))
        self.assertFalse(any("dimming" in c.fields for c in self.fake.commands))
        self.assertEqual(len([e for e in self.fake.events if e.operation == "off"]), 3)

    def test_function_support_comes_from_authenticated_resources(self):
        self.fake.resources["light"][-1].pop("color")
        self.fake.resources["light"][-1].pop("color_temperature")
        _call(self.adapter, 'refresh', "health")
        self.assertTrue(self.adapter.capabilities().on_off)
        self.assertFalse(self.adapter.capabilities().colour)
        self.assertFalse(self.adapter.capabilities().spatial)
        before = len(self.fake.calls)
        self.assertRefused("unsupported", lambda: _call(self.adapter, 'set_power', True, colour=dict(hue=90, sat=100)))
        self.assertEqual(len(self.fake.calls), before)

    def test_whole_look_preflight_refuses_hs_for_ct_only_member_before_writes(self):
        self.fake.resources["light"][-1].pop("color")
        _call(self.adapter, 'refresh', "health")
        self.assertTrue(self.adapter.capabilities().colour)
        before = len(self.fake.calls)
        self.assertRefused("unsupported", lambda: _call(self.adapter, 'set_power', True, colour=dict(hue=90, sat=100)))
        self.assertEqual(len(self.fake.calls), before)
        self.assertEqual(self.fake.commands, [])

    def test_ct_look_uses_profile_xy_when_native_ct_absent(self):
        for light in self.fake.resources["light"]:
            light.pop("color_temperature")
        _call(self.adapter, 'refresh', "health")
        _call(self.adapter, 'set_power', True, colour=dict(ct=370))
        self.assertTrue(all("color" in c.fields and "color_temperature" not in c.fields for c in self.fake.commands))

    def test_ambiguous_light_timeout_is_quarantined_without_retry(self):
        self.fake.timeout_after_write = True
        self.assertRefused("ambiguous-command", lambda: _call(self.adapter, 'set_power', False))
        self.assertEqual(len(self.fake.commands), 1)
        self.assertRefused("ambiguous-command", self.start)
        self.assertEqual(len(self.fake.commands), 1)
        self.fake.timeout_after_write = False
        _call(self.adapter, 'reconcile')
        _call(self.adapter, 'set_power', False)
        self.assertEqual(len(self.fake.commands), 4)
        self.assertFalse(self.adapter.observe().ambiguous)

    def test_passive_projections_and_listed_policy_have_zero_mutations(self):
        adapter, fake, bridge = make_hue(listed_only=True, authorized=False)
        _call(adapter, 'refresh', "health")
        before = list(fake.calls)
        for read in (adapter.observe, adapter.truth, adapter.capabilities, adapter.read_layout,
                     adapter.read_effects, adapter.read_frame, adapter.pairing_status):
            read()
        for action in (adapter.pairing_start, lambda: _call(adapter, 'set_power', False),
                       lambda: _call(adapter, 'set_power', True), lambda: _call(adapter, 'apply_colours', None),
                       lambda: _call(adapter, 'play_effect', "invalid", PlaySettings())):
            self.assertRefused("listed-only", action)
        self.assertIsNone(bridge._job)
        self.assertEqual(fake.calls, before)

    def test_aggregate_light_claim_stream_budgets_and_one_inflight(self):
        self.start()
        self.clock.advance(2)
        _call(self.adapter, 'refresh', "health")
        _call(self.adapter, 'set_power', False)
        rest = [c.at for c in self.fake.calls if c.kind != "stream"]
        self.assertTrue(all(b - a >= .125 - 1e-10 for a, b in zip(rest, rest[1:])))
        lights = [c.at for c in self.fake.calls if c.kind == "light"]
        self.assertTrue(all(b - a >= 1 / 6 - 1e-10 for a, b in zip(lights, lights[1:])))
        claims = [c.at for c in self.fake.calls if c.kind in ("claim", "release")]
        self.assertTrue(all(b - a >= 2 for a, b in zip(claims, claims[1:])))
        self.assertEqual(self.fake.max_inflight, 1)
        self.assertEqual((self.bridge.REST_INTERVAL, self.bridge.LIGHT_INTERVAL,
                          self.bridge.CLAIM_INTERVAL, self.bridge.STREAM_INTERVAL), (.125, 1 / 6, 2, .05))

    def test_no_burst_after_idle_and_no_obsolete_stream_queue(self):
        self.start()
        self.assertRefused("deadline-exceeded", self.start)
        self.clock.advance(100)
        _call(self.adapter, 'refresh', "health")
        _call(self.adapter, 'set_power', False)
        times = [c.at for c in self.fake.calls if c.kind == "light"]
        self.assertTrue(all(b - a >= 1 / 6 for a, b in zip(times, times[1:])))

    def test_throttle_retry_after_and_fallback_backoff(self):
        for retry, expected in ((7, 7), (math.nan, 1), (-1, 1), (61, 1)):
            with self.subTest(retry=retry):
                adapter, fake, bridge = make_hue()
                fake.throttle = retry
                _call(adapter, 'refresh', "health")
                first = fake.calls[-1].at
                _call(adapter, 'refresh', "health")
                if expected >= 3:
                    self.assertEqual(len(fake.calls), 1)
                    fake.clock.advance(expected)
                    _call(adapter, 'refresh', "health")
                self.assertGreaterEqual(fake.calls[-1].at - first, expected)

    def test_foreign_identity_is_absent_from_status_capture_and_errors(self):
        self.fake.external()
        _call(self.adapter, 'refresh', "health")
        self.assertRefused("syncing", self.start)
        public = json.dumps(dict(truth=self.adapter.truth().__dict__, capabilities=self.adapter.capabilities().public(),
                                 layout=self.adapter.read_layout().envelope("area"), frame=self.adapter.read_frame(),
                                 capture=[e.__dict__ for e in self.fake.events]))
        self.assertFalse(any(resource_id(n) in public for n in (1, 100, 200, 300, 701)))
        self.assertFalse(self.fake._synthetic_app in public or self.fake._synthetic_client in public)


class HueRevisionTests(ErrorAssertions, unittest.TestCase):
    def setUp(self):
        self.adapter, self.fake, self.bridge = make_hue()
        self.clock = self.fake.clock
        _call(self.adapter, 'refresh', "health")
        _call(self.adapter, 'refresh', "layout")

    def second(self):
        binding = self.fake.add_disjoint_area()
        second = HueAdapter(AdapterConfig("second-area", "hue"), bridge=self.bridge, binding=binding)
        _call(second, 'refresh', "health")
        _call(second, 'refresh', "layout")
        return second

    def test_ambiguous_write_only_quarantines_addressed_area_and_observation_reconciles(self):
        second = self.second()
        self.fake.timeout_after_write = True
        self.assertRefused("ambiguous-command", lambda: _call(self.adapter, 'set_power', True, colour=dict(ct=370)))
        self.assertTrue(self.adapter.observe().ambiguous)
        self.assertFalse(second.observe().ambiguous)
        self.fake.timeout_after_write = False
        before = len(self.fake.commands)
        _call(second, 'set_power', False)  # second area must actually be writable
        self.assertEqual(len(self.fake.commands), before + 3)
        # Guard-only reads are not an observation of the written lamps.
        self.bridge._read_areas(self.clock().mono + 2)
        self.assertTrue(self.adapter.observe().ambiguous)
        _call(second, 'refresh', "current")  # its collection observes the first area's lamps too
        self.assertTrue(self.adapter.observe().ambiguous)
        _call(self.adapter, 'reconcile')  # only this area's explicit epoch job can clear it
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertEqual(self.adapter.observed_state[0]["ct"], 370)
        self.assertEqual(self.adapter.observed_state[0]["brightness"], 78.7402)
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertEqual(self.fake.frames, [])  # reconciliation never restarts output
        state = self.adapter.observed_state
        state[0]["on"] = False
        self.assertTrue(self.adapter.observed_state[0]["on"])

    def test_definitive_device_replies_and_connect_failure_never_quarantine(self):
        for fault in (400, 404, 429, "connect"):
            with self.subTest(fault=fault):
                adapter, fake, _ = make_hue()
                _call(adapter, 'refresh', "health")
                _call(adapter, 'refresh', "layout")
                if fault == "connect":
                    fake.timeout_before_write = True
                else:
                    fake.write_reply = ClipReply(fault, dict(errors=[dict(description="synthetic-private")], data=[]), 0)
                with self.assertRaises(AdapterError) as caught:
                    _call(adapter, 'set_power', False)
                self.assertNotEqual(caught.exception.word, "ambiguous-command")
                self.assertFalse(adapter.observe().ambiguous)
                self.assertEqual(fake.commands, [])
                fake.timeout_before_write, fake.write_reply = False, None
                _call(adapter, 'set_power', False)
                self.assertEqual(len(fake.commands), 3)

    def test_success_with_warnings_is_applied_and_logs_only_fixed_name(self):
        self.fake.write_reply = lambda identity: ClipReply(200, dict(
            errors=[dict(description="device (light) has communication issues, command (.on.on) may not have effect",
                         resource="synthetic-private-warning")], data=[dict(rid=identity, rtype="light")]))
        with self.assertLogs("service.adapters.hue", level="WARNING") as logs:
            _call(self.adapter, 'set_power', True, colour=dict(ct=370))
        self.assertEqual(len(self.fake.commands), 3)
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertEqual(len(logs.output), 3)
        self.assertTrue(all(line.endswith(":clip-delivery-warning") for line in logs.output))
        self.assertNotIn("synthetic-private", str(logs.output))

    def test_off_and_explicit_stop_require_reconciliation_before_new_writes(self):
        for on, stop in ((False, False), (True, True)):
            with self.subTest(on=on, stop=stop):
                adapter, fake, _ = make_hue()
                _call(adapter, 'refresh', "health")
                fake.timeout_after_write = True
                self.assertRefused("ambiguous-command", lambda: _call(adapter, 'set_power', False))
                fake.timeout_after_write = False
                self.assertRefused("ambiguous-command", lambda: _call(adapter, 'set_power', True))
                self.assertRefused("ambiguous-command", lambda: _call(adapter, 'set_power', on, stop=stop))
                self.assertTrue(adapter.observe().ambiguous)
                _call(adapter, 'reconcile')
                self.assertFalse(adapter.observe().ambiguous)
                _call(adapter, 'set_power', on, stop=stop)

    def test_observation_started_before_ambiguous_command_cannot_clear_it(self):
        self.bridge._cancel(self.adapter, ambiguous=True)
        def intervene(method, path):
            if path.endswith("/light"):
                self.bridge._cancel(self.adapter, ambiguous=True)
        self.fake.after_request = intervene
        _call(self.adapter, 'reconcile')
        self.assertTrue(self.adapter.observe().ambiguous)
        self.fake.after_request = None
        _call(self.adapter, 'reconcile')
        self.assertFalse(self.adapter.observe().ambiguous)

    def test_health_failure_invalidates_its_surface_without_command_ambiguity(self):
        _call(self.adapter, 'apply_colours', frame_for(self.adapter))
        generation, before = self.adapter._generation, self.adapter.read_frame()
        self.fake.offline = True
        _call(self.adapter, 'refresh', "health")
        self.assertIsNone(self.bridge._health)
        self.assertGreater(self.adapter._generation, generation)
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertFalse(self.adapter.observe().ambiguous)
        self.fake.offline = False
        _call(self.adapter, 'refresh', "health")
        self.assertIsNotNone(self.bridge._health)

    def test_local_lane_refusal_keeps_committed_health_layout_and_playback(self):
        _call(self.adapter, 'apply_colours', frame_for(self.adapter))
        before = (self.adapter.read_layout(), self.adapter.read_frame(), self.adapter._generation, self.bridge._health)
        with self.bridge._io_lock:
            for surface in ("health", "layout", "current"):
                _call(self.adapter, 'refresh', surface)
        after = (self.adapter.read_layout(), self.adapter.read_frame(), self.adapter._generation, self.bridge._health)
        self.assertEqual(after, before)
        self.assertFalse(self.adapter.observe().ambiguous)

    def test_passive_projections_complete_while_background_network_is_still_blocked(self):
        second = self.second()
        entered, finish, read_done = threading.Event(), threading.Event(), threading.Event()
        failures = []
        def block(method, path):
            entered.set()
            if not finish.wait(5):
                raise AssertionError("network test watchdog")
        self.fake.before_request = block
        worker = threading.Thread(target=lambda: _call(self.adapter, 'refresh', "layout"))
        def read():
            try:
                for adapter in (self.adapter, second):
                    for projection in (adapter.observe, adapter.truth, adapter.capabilities,
                                       adapter.read_layout, adapter.read_effects, adapter.read_frame,
                                       adapter.pairing_status, adapter.pairing_start):
                        projection()
                self.bridge.guard_for(second.binding)
                self.bridge.direct_paired
            except Exception as error:
                failures.append(type(error).__name__)
            finally:
                read_done.set()
        reader = threading.Thread(target=read)
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            reader.start()
            self.assertTrue(read_done.wait(2), "passive projections waited for network release")
            self.assertFalse(finish.is_set())  # ordering proof, not a speed threshold
        finally:
            finish.set()
            worker.join(2)
            reader.join(2)
        self.assertEqual(failures, [])
        self.assertFalse(worker.is_alive() or reader.is_alive())

    def test_scheduled_health_waits_and_reserves_capacity_between_control_components(self):
        second = self.second()
        entered, finish, polled = threading.Event(), threading.Event(), threading.Event()
        errors = []
        def block(method, path):
            if method == "PUT":
                entered.set()
                if not finish.wait(5):
                    raise AssertionError("control test watchdog")
        self.fake.before_request = block
        def control():
            try:
                _call(self.adapter, 'set_power', False)
            except AdapterError as error:
                errors.append(error.word)
        worker = threading.Thread(target=control)
        poll = threading.Thread(target=lambda: (_call(second, 'refresh', "health"), polled.set()))
        health = self.bridge._health
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            poll.start()
            with self.bridge._permit:
                self.assertTrue(self.bridge._permit.wait_for(
                    lambda: any(w[1] for w in self.bridge._waiters), 2))
            self.assertFalse(polled.is_set())
            self.assertEqual(self.bridge._health, health)
            self.assertEqual(second.read_layout().status, "ready")
        finally:
            finish.set()
            worker.join(2)
            poll.join(2)
        self.assertEqual(errors, [])
        self.assertTrue(polled.is_set())
        self.assertGreater(second.observe().direct_health, health)
        self.assertEqual(self.fake.max_inflight, 1)
        self.fake.before_request = None
        _call(second, 'refresh', "health")
        self.assertTrue(second.observe().guard_known)

    def test_controller_fence_is_never_called_under_projection_lock(self):
        calls = []
        def fence():
            # RLock's owner probe is used only by this lock-order regression.
            calls.append(self.bridge._lock._is_owned())
            return True
        self.adapter._is_current = fence
        _call(self.adapter, 'set_power', False)
        self.assertTrue(calls)
        self.assertFalse(any(calls))

    def test_request_deadlines_include_arrival_and_are_never_extended(self):
        arrival = self.clock().mono
        self.bridge._next_rest = arrival + .3
        self.assertRefused("deadline-exceeded", lambda: _call(self.adapter, 'set_power', False, deadline=arrival + .2))
        self.assertLess(self.clock().mono, arrival + .2)
        self.bridge._next_rest = arrival
        self.bridge._next_claim = arrival + .3
        self.assertRefused("deadline-exceeded", lambda: _call(self.adapter, 'apply_colours', frame_for(self.adapter), deadline=arrival + .2))
        self.assertLess(self.clock().mono, arrival + .2)
        self.assertEqual(self.fake.commands, [])
        self.assertEqual(self.fake.frames, [])

    def test_default_three_second_deadline_on_power_and_frame(self):
        arrival = self.clock().mono
        self.bridge._next_rest = arrival + 3.01
        self.assertRefused("deadline-exceeded", lambda: _call(self.adapter, 'set_power', False))
        self.bridge._next_rest = arrival
        self.bridge._next_claim = arrival + 3.01
        self.assertRefused("deadline-exceeded", lambda: _call(self.adapter, 'apply_colours', frame_for(self.adapter)))
        self.assertLess(self.clock().mono, arrival + 3)
        self.assertEqual(self.fake.commands, [])
        self.assertEqual(self.fake.frames, [])

    def test_authoritative_guard_window_includes_slot_wait_and_is_two_seconds(self):
        arrival = self.clock().mono
        self.bridge._next_rest = arrival + .5
        self.fake.latency = 1.6
        self.assertRefused("sync-unknown", lambda: self.bridge.authoritative(
            self.adapter, arrival + 3, self.adapter._generation))
        self.assertLessEqual(self.clock().mono, arrival + 2)
        self.assertLessEqual(self.fake.timeouts[-1], 1.5)
        arrival = self.clock().mono
        self.bridge._next_rest = arrival + .5
        self.assertFalse(self.bridge.refresh_guard())
        self.assertLessEqual(self.clock().mono, arrival + 2)
        self.assertLessEqual(self.fake.timeouts[-1], 1.5)

    def test_authoritative_guard_precedes_owned_lease_release(self):
        _call(self.adapter, 'apply_colours', frame_for(self.adapter))
        self.clock.advance(2)
        _call(self.adapter, 'refresh', "health")
        release_attempts = []
        original = self.fake.release_if_owned
        def release(*args, **kwargs):
            release_attempts.append(True)
            return original(*args, **kwargs)
        self.fake.release_if_owned = release
        def foreign(method, path):
            if method == "GET" and path.endswith("entertainment_configuration"):
                self.fake.external(2)
        self.fake.before_request = foreign
        self.assertRefused("syncing", lambda: _call(self.adapter, 'set_power', False))
        self.assertEqual(release_attempts, [])
        self.assertEqual(self.fake.commands, [])

    def test_each_member_gets_a_guard_after_a_prior_member_write(self):
        def foreign(method, path):
            if method == "PUT":
                self.fake.external(2)
        self.fake.after_request = foreign
        self.assertRefused("syncing", lambda: _call(self.adapter, 'set_power', False))
        self.assertEqual(len(self.fake.commands), 1)

    def test_inactive_area_with_streamer_is_unknown_not_idle(self):
        self.fake.area()["active_streamer"] = ref("auth_v1", 701)
        _call(self.adapter, 'refresh', "health")
        self.assertFalse(self.adapter.observe().guard_known)
        self.assertRefused("sync-unknown", lambda: _call(self.adapter, 'set_power', False))
        self.assertEqual(self.fake.commands, [])

    def test_light_bucket_is_independently_enforced_without_guard_spacing(self):
        start = len(self.fake.calls)
        for _ in range(3):
            self.bridge._request("PUT", "/clip/v2/resource/light/" + self.fake.binding.elements[0].light,
                                 body=dict(on=dict(on=False)), deadline=self.clock().mono + 3,
                                 kind="light", adapter=self.adapter)
        times = [call.at for call in self.fake.calls[start:]]
        self.assertTrue(all(b - a >= 1 / 6 - 1e-10 for a, b in zip(times, times[1:])))

    def test_asymmetric_screen_y_and_bottom_path_direction(self):
        geometry = self.adapter.read_layout().geometry
        geometry["channels"][4].update(x=.25, z=-.9)
        geometry["channels"][5].update(x=1.5, z=-.2)
        points = {p["id"]: p for p in tv_path(geometry)["points"]}
        self.assertEqual(points["channel:0"]["y"], 1)
        self.assertEqual(points["channel:1"]["y"], 0)
        self.assertEqual(points["channel:4"]["y"], .9)
        self.assertEqual(points["channel:4"]["position"], .9375)
        self.assertEqual(points["channel:5"]["y"], .2)
        self.assertEqual(points["channel:5"]["position"], .55)

    def test_reversed_or_rotated_strip_order_is_refused(self):
        geometry = self.adapter.read_layout().geometry
        for order in (list(reversed(geometry["strip_order"])), geometry["strip_order"][1:] + geometry["strip_order"][:1]):
            with self.subTest(order=order):
                changed = dict(geometry, strip_order=order)
                self.assertRefused("bad-request", lambda: tv_path(changed))

    def test_colour_and_state_events_never_invalidate_geometry(self):
        before = self.adapter.read_layout()
        for kind, identity, fields in (
                ("light", self.fake.binding.elements[0].light, dict(gradient=dict(points=[dict(color=dict(xy=dict(x=.4, y=.4)))]))),
                ("light", self.fake.binding.elements[1].light, dict(on=dict(on=False),
                    owner=dict(rtype="device", rid=self.fake.binding.elements[1].device))),
                ("device", self.fake.binding.elements[0].device, dict(metadata=dict(name="Synthetic name"))),
                ("entertainment", self.fake.binding.elements[0].service, dict(status="idle")),
                ("entertainment_configuration", self.fake.binding.area, dict(status="inactive"))):
            self.fake.event(self.bridge, dict(id=identity, type=kind, **fields))
            self.assertEqual(self.adapter.read_layout(), before)
        # A full state event can repeat/reorder the unchanged channel table.
        self.fake.event(self.bridge, dict(id=self.fake.binding.area, type="entertainment_configuration",
            status="inactive", channels=deepcopy(self.fake.area()["channels"][::-1])))
        self.assertEqual(self.adapter.read_layout(), before)
        for light in self.fake.resources["light"]:
            light.update(on=dict(on=False), color=dict(xy=dict(x=.6, y=.2)))
        _call(self.adapter, 'refresh', "layout")
        self.assertEqual(self.adapter.read_layout().revision, before.revision)

    def test_topology_event_invalidates_layout_and_cannot_be_overwritten_by_old_poll(self):
        def topology(method, path):
            if path.endswith("/device"):
                self.fake.event(self.bridge, dict(id=self.fake.binding.elements[0].light,
                                                 type="light", gradient=dict(points_capable=4)))
        self.fake.after_request = topology
        _call(self.adapter, 'refresh', "layout")
        self.assertEqual(self.adapter.read_layout().status, "unavailable")
        self.fake.after_request = None
        _call(self.adapter, 'refresh', "layout")
        self.assertEqual(self.adapter.read_layout().status, "ready")

    def test_unknown_active_area_without_channels_invalidates_guard(self):
        self.fake.event(self.bridge, dict(id=resource_id(7000), type="entertainment_configuration", status="active"))
        self.assertFalse(self.adapter.observe().guard_known)
        self.assertRefused("sync-unknown", lambda: _call(self.adapter, 'set_power', False))
        self.assertEqual(self.fake.commands, [])

    def test_ha_mode_uses_public_direct_pairing_and_guard_without_io(self):
        fake = HueBridgeFake(authorized=False)
        bridge = HueBridge(fake, clock=fake.clock, wait=fake.clock.advance)
        # No HueAdapter is constructed: all output for this area belongs to HA.
        config = AdapterConfig("ha-area", "hue", mode="home-assistant")
        def truth():
            known, external = bridge.guard_for(fake.binding, at=fake.clock())
            return connection_truth(config, RouteObservation(
                selected="home-assistant", direct_paired=bridge.direct_paired,
                ha_bound=True, ha_authorized=True, ha_usable=True, ha_health=fake.clock().mono,
                guard_known=known, external_sync=external), fake.clock())
        before = list(fake.calls)
        row = truth()
        self.assertTrue(row.paired)
        self.assertFalse(row.connection["direct_paired"])
        self.assertEqual(row.connection["blocked"], "sync-unknown")
        self.assertEqual(fake.calls, before)
        self.assertFalse(bridge.refresh_guard())
        self.assertFalse(bridge.direct_paired)
        fake.authorized = True
        self.assertTrue(bridge.refresh_guard())
        self.assertTrue(truth().connection["direct_paired"])
        self.assertEqual(truth().state, "ready")
        fake.external(2)
        fake.event(bridge, dict(fake.area(2)))
        self.assertEqual(truth().state, "syncing")  # an HA-only guard also sees SSE
        fake.clock.advance(3)
        self.assertEqual(truth().state, "syncing")  # foreign evidence outranks stale guard
        self.assertEqual(fake.commands, [])
        self.assertIsNone(bridge._job)

    def test_null_ct_uses_observed_mirek_schema_and_brightness_minimum(self):
        for light in self.fake.resources["light"]:
            light["color_temperature"] = dict(mirek=None, mirek_schema=dict(mirek_minimum=200, mirek_maximum=454))
            light["dimming"]["min_dim_level"] = 2
        _call(self.adapter, 'refresh', "health")
        _call(self.adapter, 'set_power', True, colour=dict(ct=500), brightness=1)
        self.assertTrue(all(command.fields["color_temperature"] == dict(mirek=454) for command in self.fake.commands))
        self.assertTrue(all(command.fields["dimming"]["brightness"] == 2 for command in self.fake.commands))
        _call(self.adapter, 'set_power', True, colour=dict(ct=153))
        self.assertTrue(all(command.fields["color_temperature"] == dict(mirek=200) for command in self.fake.commands[-3:]))

    def test_sse_batches_reuse_connection_and_eof_cancels_without_release(self):
        _call(self.adapter, 'apply_colours', frame_for(self.adapter))
        before, generation = self.adapter.read_frame(), self.adapter._generation
        connections = []
        def events(**kwargs):
            connections.append(True)
            yield "batch-1", []
            yield "batch-2", []
        self.fake.events.source = events
        self.bridge.pump_events(limit=1)
        self.assertTrue(self.bridge._events_healthy)
        self.bridge.pump_events(limit=1)
        self.assertEqual(len(connections), 1)
        self.bridge.pump_events(limit=1)  # EOF -> REST collection read
        self.assertTrue(self.adapter.observe().guard_known)
        self.assertFalse(self.bridge._events_healthy)
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertGreater(self.adapter._generation, generation)
        self.assertIs(self.bridge._leases[self.fake.binding.area], self.adapter)
        self.assertFalse(any(call.kind == "release" for call in self.fake.calls))
        class BrokenReader:
            def __iter__(self):
                return self
            def __next__(self):
                raise StopIteration()
            def close(self):
                raise RuntimeError("synthetic close failure")
        self.fake.events.source = lambda **kwargs: BrokenReader()
        self.bridge.pump_events(limit=1)
        self.assertTrue(self.adapter.observe().guard_known)
        self.assertGreater(self.adapter._generation, generation)
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertRefused("deadline-exceeded", lambda: _call(self.adapter, 'apply_colours', frame_for(self.adapter)))

    def test_duplicate_bridge_objects_cannot_split_ownership_or_budgets(self):
        self.assertRefused("bad-request", lambda: HueBridge(self.fake))
        options = dict(bridge_id=HueTLSFake.bridge_id, bridge_mac=HueTLSFake.bridge_mac)
        first = HueBridge(HueHTTPS(**options))
        self.assertRefused("bad-request", lambda: HueBridge(HueHTTPS("https://192.0.2.1", **options)))
        self.assertFalse(first.direct_paired)

    def test_impossible_large_look_is_rejected_before_first_member_write(self):
        # Twelve members cost >=25 REST slots (>3s), even with zero latency.
        fake = HueBridgeFake()
        # Extend with genuinely distinct reviewed outputs, not duplicate aliases.
        first = fake.binding.elements[0]
        elements = list(fake.binding.elements)
        channels = deepcopy(fake.area()["channels"])
        for i in range(3, 12):
            element = replace(first, id=i, service=resource_id(4000+i),
                              light=resource_id(5000+i), device=resource_id(6000+i))
            elements.append(element)
            wire = 40 + i
            channels.append(dict(channel_id=wire, position=dict(x=.5,y=0,z=-1),
                                 members=[dict(service=dict(rtype="entertainment",rid=element.service), index=0)]))
            light = deepcopy(fake.resources["light"][0])
            light.update(id=element.light, owner=dict(rtype="device",rid=element.device))
            fake.resources["light"].append(light)
        fake.area()["channels"] = channels
        mapping = fake.binding.channels + tuple((40+i, i+3) for i in range(3,12))
        binding = HueBinding(fake.binding.area, tuple(elements), mapping, fake.binding.strip_order)
        bridge = HueBridge(fake, clock=fake.clock, wait=fake.clock.advance)
        adapter = HueAdapter(AdapterConfig("large-area", "hue"), bridge=bridge, binding=binding)
        _call(adapter, 'refresh', "health")
        self.assertRefused("deadline-exceeded", lambda: _call(adapter, 'set_power', False))
        self.assertEqual(fake.commands, [])


class HuePairingTests(ErrorAssertions, unittest.TestCase):
    def test_button_job_validation_custody_and_public_reply(self):
        adapter, fake, bridge = make_hue(authorized=False)
        out, saved = io.StringIO(), []
        def store(owner, material, *, deadline, is_current):
            self.assertTrue(is_current())
            self.assertLess(fake.clock().mono, deadline)
            self.assertTrue(set(json.loads(material)) == {"application_key", "client_key"})
            saved.append(True)
            return fake.store(owner, material, deadline=deadline, is_current=is_current)
        bridge._store = store
        with redirect_stdout(out), redirect_stderr(out):
            self.assertEqual(_call(adapter, 'pairing_start').body(), dict(contract_version=3, paired=False))
            self.assertFalse(bridge.poll_pairing())
            self.assertFalse(adapter.pairing_status())
            fake.button = True
            fake.clock.advance(2)
            self.assertTrue(bridge.poll_pairing())
            self.assertEqual(_call(adapter, 'pairing_start').body(), dict(contract_version=3, paired=True))
        self.assertEqual(saved, [True])
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(len([c for c in fake.calls if c.kind == "pair"]), 2)

    def test_repeat_pending_does_not_extend_original_deadline(self):
        adapter, fake, bridge = make_hue(authorized=False)
        _call(adapter, 'pairing_start')
        first = bridge._job.deadline
        fake.clock.advance(29)
        self.assertEqual(_call(adapter, 'pairing_start').status, 202)
        self.assertEqual(bridge._job.deadline, first)
        fake.button = True
        fake.clock.advance(1)
        self.assertFalse(bridge.poll_pairing())
        self.assertEqual(fake.calls, [])
        self.assertFalse(adapter.pairing_status())

    def test_poll_spacing_and_status_never_do_pairing_work(self):
        adapter, fake, bridge = make_hue(authorized=False)
        _call(adapter, 'pairing_start')
        bridge.poll_pairing()
        for _ in range(10):
            adapter.pairing_status()
            bridge.poll_pairing()
        self.assertEqual(len(fake.calls), 1)
        fake.clock.advance(1)
        bridge.poll_pairing()
        self.assertEqual(len(fake.calls), 1)
        fake.clock.advance(1)
        bridge.poll_pairing()
        self.assertEqual([c.at for c in fake.calls], [0, 2])

    def test_failed_or_late_storage_never_publishes_paired(self):
        for failure in ("false", "raise", "late"):
            with self.subTest(failure=failure):
                adapter, fake, bridge = make_hue(authorized=False)
                def store(owner, material, **kwargs):
                    if failure == "raise":
                        raise RuntimeError("synthetic storage failure")
                    if failure == "late":
                        fake.clock.advance(30)
                    return failure != "false"
                bridge._store = store
                fake.button = True
                _call(adapter, 'pairing_start')
                self.assertFalse(bridge.poll_pairing())
                self.assertFalse(adapter.pairing_status())
                self.assertIsNone(bridge._job)

    def test_validation_timeout_has_no_storage_callback(self):
        adapter, fake, bridge = make_hue(authorized=False)
        saved = []
        bridge._store = lambda *a, **k: saved.append(True)
        fake.button = True
        def slow(method, path):
            if method == "GET":
                fake.clock.advance(30)
        fake.after_request = slow
        _call(adapter, 'pairing_start')
        self.assertFalse(bridge.poll_pairing())
        self.assertEqual(saved, [])
        self.assertFalse(adapter.pairing_status())

    def test_definitive_unauthorized_revokes_shared_validation(self):
        adapter, fake, _ = make_hue()
        _call(adapter, 'refresh', "health")
        self.assertTrue(adapter.pairing_status())
        fake.unauthorized = True
        _call(adapter, 'refresh', "health")
        self.assertFalse(adapter.pairing_status())

    def test_slow_storage_leaves_passive_reads_available_and_job_single(self):
        adapter, fake, bridge = make_hue(authorized=False)
        entered, finish = threading.Event(), threading.Event()
        result = []
        def store(owner, material, **kwargs):
            entered.set()
            if not finish.wait(2):
                return False
            return fake.store(owner, material, **kwargs)
        bridge._store = store
        fake.button = True
        _call(adapter, 'pairing_start')
        worker = threading.Thread(target=lambda: result.append(bridge.poll_pairing()))
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertFalse(adapter.pairing_status())
            self.assertEqual(_call(adapter, 'pairing_start').status, 202)
            self.assertFalse(bridge.poll_pairing())
            self.assertEqual(len([c for c in fake.calls if c.kind == "pair"]), 1)
        finally:
            finish.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result, [True])


class HueTransportTests(ErrorAssertions, unittest.TestCase):
    def test_https_only_verified_tls_and_closed_endpoints(self):
        for endpoint in ("http://127.0.0.1", "https://user:password@127.0.0.1", "https://127.0.0.1/path"):
            self.assertRefused("bad-request", lambda: HueHTTPS(endpoint))
        context = ssl._create_unverified_context()
        self.assertRefused("bad-request", lambda: HueHTTPS(context=context))
        transport = HueHTTPS()
        for method, path, body in (("GET", "/api/config", None),
                                   ("PUT", "/clip/v2/resource/entertainment_configuration/" + resource_id(1), {"action": "start"}),
                                   ("GET", "/clip/v2/resource/light?all=true", None)):
            self.assertRefused("unsupported", lambda: transport.request(method, path, body))

    def test_https_application_header_and_post_generateclientkey(self):
        checks = []
        synthetic = dict(application_key="synthetic-test-only", client_key="00" * 16)
        class Response:
            status = 200
            def read(self, limit):
                return b'{"errors":[],"data":[]}'
            def getheader(self, name):
                return None
        class Connection(_BridgeHTTPSConnection):
            def __init__(self, host, port, **kwargs):
                super().__init__(host, port, **kwargs)
                checks.append(host == "127.0.0.1" and port == 443)
            def connect(self):
                pass
            def request(self, method, path, body, headers):
                checks.append(headers.get("hue-application-key") == synthetic["application_key"])
            def getresponse(self):
                return Response()
            def close(self):
                pass
        with patch("service.adapters.hue._BridgeHTTPSConnection", Connection):
            transport = HueHTTPS(load_credentials=lambda: synthetic, bridge_id="020000fffe000001", bridge_mac="02:00:00:00:00:01")
            self.assertEqual(transport.request("GET", "/clip/v2/resource/light").status, 200)
        self.assertTrue(all(checks))
        self.assertTrue(HueHTTPS._allowed("POST", "/api", dict(devicetype="lightycon#local", generateclientkey=True)))

    def test_strict_raw_json_bounds_and_safe_errors(self):
        for raw in (b'{"data":[],"data":[]}', b'{"x":NaN}', b'{"x":"\\ud800"}', b"x" * (1048576 + 1)):
            self.assertRefused("device-unreachable", lambda: _decode(raw))
        self.assertFalse("payload" in repr(ClipReply(200, {"payload": "synthetic-private"})))

    def test_sse_header_bounded_parser_and_disconnect_guard(self):
        checks = []
        synthetic = dict(application_key="synthetic-test-only", client_key="00" * 16)
        lines = [b": heartbeat\n", b"\n", b"id: opaque-1\n", b'data: [{"type":"update",\n',
                 b'data: "data":[]}]\n', b"\n", b""]
        class Response:
            status = 200
            def readline(self, limit):
                return lines.pop(0)
            def getheader(self, name, default=""):
                return "text/event-stream; charset=utf-8"
        class Connection:
            def connect(self):
                pass
            def request(self, method, path, *, headers):
                checks.append(method == "GET" and path == "/eventstream/clip/v2"
                              and headers.get("Accept") == "text/event-stream"
                              and headers.get("hue-application-key") == synthetic["application_key"])
            def getresponse(self):
                return Response()
            def close(self):
                pass
        transport = HueHTTPS(load_credentials=lambda: synthetic)
        with patch.object(transport, "_connection", return_value=Connection()):
            events = list(transport.events())
        self.assertTrue(all(checks))
        self.assertEqual(events, [("opaque-1", [dict(type="update", data=[])])])
        adapter, fake, bridge = make_hue()
        _call(adapter, 'refresh', "health")
        bridge.pump_events()
        self.assertTrue(adapter.observe().guard_known)  # EOF triggers an authoritative read

    def test_absolute_deadline_stops_slow_drip_read(self):
        now = [0]
        class Raw:
            def read1(self, size):
                now[0] += .6
                return b"x"
        class Socket:
            def settimeout(self, remaining):
                pass
        with patch("service.adapters.hue.time.monotonic", side_effect=lambda: now[0]):
            reader = _DeadlineReader(Raw(), Socket(), 2)
            with self.assertRaises(TimeoutError):
                reader.read(20)
        self.assertLess(now[0], 3)


class HueTLSAndFramingTests(ErrorAssertions, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = HueTLSFake().__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.fake.__exit__()

    def transport(self, **overrides):
        options = dict(bridge_id=self.fake.bridge_id, bridge_mac=self.fake.bridge_mac,
                       context=self.fake.context,
                       load_credentials=lambda: dict(application_key="synthetic-test-only", client_key="00" * 16))
        options.update(overrides)
        return self.fake.attach(HueHTTPS(self.fake.endpoint, **options))

    def setUp(self):
        self.fake.payload = b'{"errors":[],"data":[]}'
        self.fake.content_type, self.fake.chunked = "application/json", False

    def test_ip_connection_verifies_cn_bridge_id_and_ca_for_plain_and_chunked_json(self):
        for chunked in (False, True):
            self.fake.chunked = chunked
            self.assertEqual(self.transport().request("GET", "/clip/v2/resource/light").body,
                             dict(errors=[], data=[]))
        self.assertTrue(self.fake.server_names)
        self.assertEqual(self.fake.server_names[-1], self.fake.bridge_id)

    def test_wrong_identity_or_untrusted_ca_fails_before_write_without_ambiguity(self):
        body = dict(on=dict(on=False))
        wrong = self.transport(bridge_id="020000fffe000002", bridge_mac="02:00:00:00:00:02")
        self.assertRefused("device-unreachable", lambda: wrong.request("PUT", "/clip/v2/resource/light/" + resource_id(200), body))
        untrusted = self.transport(context=None)  # shipped vendor roots do not trust our fake
        self.assertRefused("device-unreachable", lambda: untrusted.request("PUT", "/clip/v2/resource/light/" + resource_id(200), body))

    def test_shipped_roots_are_loadable_and_identity_matches_configured_mac(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cadata=HUE_ROOT_CA_PEM)
        self.assertEqual(len(context.get_ca_certs()), 2)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        self.assertRefused("bad-request", lambda: HueHTTPS(bridge_id=self.fake.bridge_id,
                                                           bridge_mac="02:00:00:00:00:02"))
        self.assertRefused("bad-request", lambda: HueHTTPS(bridge_id=self.fake.bridge_id.upper(),
                                                           bridge_mac=self.fake.bridge_mac))

    def test_chunked_sse_crossing_line_and_chunk_boundaries(self):
        self.fake.chunked, self.fake.content_type = True, "text/event-stream"
        self.fake.payload = b': heartbeat\n\nid: opaque-tls-1\ndata: [{"type":"update",\ndata: "data":[]}]\n\n'
        self.assertEqual(list(self.transport().events()), [("opaque-tls-1", [dict(type="update", data=[])])])

    def test_sse_body_uses_rolling_idle_timeout_beyond_header_deadline(self):
        now, timeouts = [0], []
        raw = io.BytesIO(b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n')
        class Raw:
            def read1(self, size):
                return raw.read(size)
            def close(self):
                pass
        class Socket:
            def makefile(self, *args):
                return Raw()
            def settimeout(self, value):
                timeouts.append(value)
        with patch("service.adapters.hue.time.monotonic", side_effect=lambda: now[0]):
            sock = Socket()
            response = http.client.HTTPResponse(sock)
            response.fp = _DeadlineReader(response.fp, sock, 2)
            response.begin()
            response.fp.stream_mode(60)
            # Later heartbeats and a data event arrive well beyond two seconds.
            now[0] = 45
            payload = b': heartbeat\n\nid: later\ndata: []\n\n'
            raw = io.BytesIO(f"{len(payload):x}\r\n".encode() + payload + b'\r\n0\r\n\r\n')
            self.assertEqual(response.readline(), b': heartbeat\n')
            self.assertEqual(response.readline(), b'\n')
            self.assertEqual(response.readline(), b'id: later\n')
            self.assertEqual(response.readline(), b'data: []\n')
            self.assertEqual(response.readline(), b'\n')
            self.assertEqual(response.readline(), b'')
        self.assertEqual(timeouts[-1], 60)
        self.fake.chunked, self.fake.content_type = True, "text/event-stream"
        self.fake.payload = b": heartbeat\n\nid: later\ndata: []\n\n"
        transport = self.transport()
        create = transport._connection
        now[0] = 0
        def connection(timeout):
            result = create(timeout)
            getresponse = result.getresponse
            def headers_then_late_body():
                response = getresponse()
                now[0] = 45
                return response
            result.getresponse = headers_then_late_body
            return result
        transport._connection = connection
        with patch("service.adapters.hue.time.monotonic", side_effect=lambda: now[0]):
            self.assertEqual(list(transport.events()), [("later", [])])

    def test_transport_distinguishes_connect_failure_from_post_send_timeout(self):
        class Connection:
            def connect(self):
                pass
            def request(self, *args):
                pass
            def getresponse(self):
                raise TimeoutError()
            def close(self):
                pass
        transport = self.transport()
        with patch.object(transport, "_connection", return_value=Connection()):
            self.assertRefused("ambiguous-command", lambda: transport.request(
                "PUT", "/clip/v2/resource/light/" + resource_id(200), dict(on=dict(on=False))))
        with patch.object(transport, "_connection", side_effect=ssl.SSLCertVerificationError()):
            self.assertRefused("device-unreachable", lambda: transport.request(
                "PUT", "/clip/v2/resource/light/" + resource_id(200), dict(on=dict(on=False))))

    def test_tcp_and_tls_share_one_absolute_handshake_deadline(self):
        now, timeouts = [0], []
        class Socket:
            def settimeout(self, value):
                timeouts.append(value)
            def setsockopt(self, *args):
                self.linger = args[-1]
            def getsockopt(self, *args):
                return self.linger
            def close(self):
                pass
        class Context:
            def wrap_socket(self, sock, *, server_hostname):
                now[0] += 1.3
                return sock
        def tcp(connection):
            now[0] += .8
            connection.sock = Socket()
        with patch("service.adapters.hue.time.monotonic", side_effect=lambda: now[0]):
            connection = HueHTTPS(self.fake.endpoint, bridge_id=self.fake.bridge_id,
                                  bridge_mac=self.fake.bridge_mac, context=self.fake.context)._connection(2)
            connection._context = Context()
            with patch("service.adapters.hue.http.client.HTTPConnection.connect", tcp):
                with self.assertRaises(TimeoutError):
                    connection.connect()
        self.assertAlmostEqual(timeouts[0], 1.2)
        self.assertAlmostEqual(now[0], 2.1)
        with patch("service.adapters.hue.time.monotonic", side_effect=lambda: now[0]):
            connection = HueHTTPS(self.fake.endpoint, bridge_id=self.fake.bridge_id,
                                  bridge_mac=self.fake.bridge_mac, context=self.fake.context)._connection(2)
            now[0] += 3
            with patch("service.adapters.hue.http.client.HTTPConnection.connect") as connect:
                with self.assertRaises(TimeoutError):
                    connection.connect()
                connect.assert_not_called()  # expired work never starts TCP


if __name__ == "__main__":
    unittest.main()
