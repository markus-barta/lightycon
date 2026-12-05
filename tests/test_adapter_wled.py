"""WLED adapter, exact fake wire expansion, safety and budget acceptance."""

from copy import deepcopy
from dataclasses import replace
import json
import math
import itertools
import socket
import threading
import unittest
from unittest.mock import patch

from service.adapters.base import (
    Adapter, AdapterConfig, AdapterError, ColourFrame, DispatchContext, DispatchResult,
    PlaySettings, Sample, public_times, revision,
)
from service.adapters.memory import ManualClock
from service.adapters.wled import (
    WledAdapter, WledCallError, WledThrottle, WledTransport, WireEvidence, colour_rgb, validate_state,
    _contract_samples, document_capacity, document_memory, ROOT_STATE_KEYS, SEGMENT_STATE_KEYS,
)
from fakes.wled_calls import call as fixture_call
from fakes.wled_fake import WledFake, grouped_strip, matrix_fixture, segment
from test_adapter_interface import AdapterConformance, ErrorAssertions, _call as dispatch_call


class FakeOracle:
    def setUp(self):
        WledFake.instances = []
        super().setUp()

    def tearDown(self):
        try:
            for fake in WledFake.instances:
                self.assertEqual(fake.violations, [], "independent fake parser rejected adapter output")
        finally:
            WledFake.instances = []
            super().tearDown()


class WledTests(FakeOracle, ErrorAssertions, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.fake = WledFake()
        self.adapter = self.fake.adapter()
        fixture_call(self.adapter, 'refresh', "health")

    def ready(self, fake=None, evidence=None):
        if fake is not None:
            self.fake, self.adapter = fake, fake.adapter(evidence=evidence)
            fixture_call(self.adapter, 'refresh', "health")
        fixture_call(self.adapter, 'refresh', "layout")
        self.assertEqual(self.adapter.read_layout().status, "ready")
        return self.adapter.read_layout()

    def frame(self, colours=None, **settings):
        layout = self.adapter.read_layout()
        colours = colours or [dict(hue=(i*90) % 360, sat=100) for i in range(len(layout.path["points"]))]
        return ColourFrame(.125, PlaySettings(**settings), tuple(
            Sample(point["id"], colour) for point, colour in zip(layout.path["points"], colours)), layout.revision)

    def writes(self):
        return [r for r in self.fake.requests if r[1] == "POST"]

    def test_inert_construction_and_no_auth_even_offline(self):
        fake = WledFake()
        with patch.object(socket, "socket", side_effect=AssertionError("no sockets")):
            adapter = fake.adapter()
            self.assertIsInstance(adapter, Adapter)
            self.assertEqual(fake.requests, [])
            self.assertTrue(adapter.pairing_status())
            self.assertEqual(fixture_call(adapter, 'pairing_start').body(), dict(contract_version=3, paired=True))
            self.assertFalse(adapter.truth().reachable)
            self.assertEqual(fake.requests, [])

    def test_passive_projections_are_detached_and_do_not_poll(self):
        self.ready()
        fixture_call(self.adapter, 'refresh', "effect-list")
        fixture_call(self.adapter, 'refresh', "current")
        before = deepcopy(self.fake.requests)
        layout = self.adapter.read_layout()
        self.assertEqual(layout.revision, revision(dict(geometry=layout.geometry, path=layout.path)))
        layout.path["points"].clear()
        for read in (self.adapter.truth, self.adapter.observe, self.adapter.capabilities,
                     self.adapter.read_effects, self.adapter.read_frame, self.adapter.pairing_status):
            read()
        self.assertEqual(self.fake.requests, before)
        self.assertTrue(self.adapter.read_layout().path["points"])

    def test_strip_layout_exact_points(self):
        layout = self.ready()
        self.assertEqual(layout.path, dict(rule="strip-v1", coordinate_space="normalized-device", aspect=1,
            points=[dict(id=f"seg:0:{i}", x=x, y=.5, position=i/4, placed="device")
                    for i, x in enumerate((0, .3333, .6667, 1))]))
        self.assertEqual(layout.geometry["led_count"], 4)

    def test_grouping_spacing_mirror_exact_sample_count_and_expansion(self):
        self.ready(grouped_strip())
        frame = self.frame([dict(hue=0, sat=100), dict(hue=120, sat=100)])
        self.assertEqual([s.point for s in frame.samples], ["seg:0:0", "seg:0:1"])
        result = fixture_call(self.adapter, 'apply_colours', frame)
        self.assertEqual({a for a, c in self.fake.pixels.items() if c == (255, 0, 0)}, {0, 1, 9, 10})
        self.assertEqual({a for a, c in self.fake.pixels.items() if c == (0, 255, 0)}, {3, 4, 6, 7})
        self.assertTrue({2, 5, 8}.isdisjoint(self.fake.pixels))
        self.assertEqual(len(result["samples"]), 2)
        self.assertEqual(self.writes()[-1][3]["seg"][0]["i"], [0, "FF0000", 1, "00FF00"])

    def test_offset_reverse_is_applied_once_and_wire_index_is_not_physical(self):
        fake = WledFake(count=8, segments=[segment(start=2, stop=8, rev=True, of=2)])
        self.ready(fake)
        frame = self.frame([dict(hue=0, sat=100)] + [dict(hue=120, sat=100)]*5)
        fixture_call(self.adapter, 'apply_colours', frame)
        # Contract a=2 -> t=2 -> destination=2+(5-2)=5.
        self.assertEqual({a for a, c in fake.pixels.items() if c == (255, 0, 0)}, {5})
        self.assertEqual(set(fake.pixels), set(range(2, 8)))
        self.assertNotEqual(self.adapter._plan["seg:0:0"], (5,))

    def test_partial_group_and_single_sample(self):
        fake = WledFake(count=5, segments=[segment(stop=5, grp=3, spc=1)])
        self.ready(fake)
        fixture_call(self.adapter, 'apply_colours', self.frame([dict(hue=0, sat=100), dict(hue=120, sat=100)]))
        self.assertEqual(set(fake.pixels), {0, 1, 2, 4})
        fake = WledFake(count=3, segments=[segment(stop=3, grp=3)])
        layout = self.ready(fake)
        self.assertEqual(layout.path["points"], [dict(id="seg:0:0", x=.5, y=.5, position=0, placed="device")])

    def test_multiple_segments_sort_path_and_current_numerically(self):
        fake = WledFake(count=8, segments=[segment(12, 4, 8, fx=3), segment(2, 0, 4, fx=1)])
        layout = self.ready(fake)
        self.assertEqual([p["id"] for p in layout.path["points"][:4]], ["seg:2:0", "seg:12:0", "seg:2:1", "seg:12:1"])
        fixture_call(self.adapter, 'refresh', "effect-list")
        fixture_call(self.adapter, 'refresh', "current")
        effects = self.adapter.read_effects()
        self.assertEqual([(c.scope, c.effect.id) for c in effects.current], [("segment:2", "wled:1"), ("segment:12", "wled:3")])

    def test_matrix_serpentine_gaps_reversed_segments_and_grouped_mirror(self):
        fake, evidence = matrix_fixture()
        layout = self.ready(fake, evidence)
        self.assertEqual(layout.path["rule"], "clockwise-v1")
        self.assertEqual(layout.path["aspect"], 1.5)
        self.assertEqual(layout.geometry["matrix"]["map"], [0, 1, -1, 2, 6, 5, 4, 3, 7, -1, 8, 9])
        self.assertEqual(len(layout.path["points"]), 6)
        fixture_call(self.adapter, 'apply_colours', self.frame([dict(hue=120, sat=100)]*6))
        self.assertEqual(set(fake.pixels), {0, 1, 2, 4, 5, 6, 7, 8, 9})
        self.assertNotIn(3, fake.pixels)  # segment 2's spacing LED
        self.assertTrue(all(c == (0, 255, 0) for c in fake.pixels.values()))

    def test_unknown_2d_firmware_or_changed_evidence_is_unsupported(self):
        for kind in ("absent", "wrong-firmware", "wrong-geometry", "wrong-expansion"):
            fake, evidence = matrix_fixture()
            if kind == "absent": evidence = None
            if kind == "wrong-firmware": evidence = replace(evidence, firmware="unverified")
            if kind == "wrong-geometry": evidence = replace(evidence, geometry_revision="0"*64)
            if kind == "wrong-expansion": evidence = replace(evidence, expansion=evidence.expansion[:-1])
            adapter = fake.adapter(evidence=evidence)
            fixture_call(adapter, 'refresh', "health")
            fixture_call(adapter, 'refresh', "layout")
            self.assertEqual((adapter.read_layout().status, adapter.read_layout().reason), ("unsupported", "not-supported"), kind)
            self.assertFalse(adapter.capabilities().spatial)
            self.assertEqual([r for r in fake.requests if r[1] == "POST"], [])

    def test_device_matrix_without_ledmap_requires_exact_reviewed_evidence(self):
        fake, evidence = matrix_fixture()
        mapping = tuple(fake.mapping["map"])
        geometry = dict(type="wled", led_count=12,
                        matrix=dict(width=4, height=3, map=list(mapping), source="device-matrix"),
                        segments=[dict(id=s["id"], start=s["start"], stop=s["stop"],
                            start_y=s["startY"], stop_y=s["stopY"], grouping=s["grp"], spacing=s["spc"],
                            offset=s["of"], reverse=s["rev"], mirror=s["mi"], reverse_y=s["rY"],
                            mirror_y=s["mY"], transpose=s["tp"]) for s in fake.state["seg"]])
        evidence = replace(evidence, geometry_revision=revision(geometry), device_matrix=mapping)
        fake.mapping = None
        layout = self.ready(fake, evidence)
        self.assertEqual(layout.geometry["matrix"]["source"], "device-matrix")
        fixture_call(self.adapter, 'apply_colours', self.frame([dict(ct=370)]*6))
        self.assertEqual(set(fake.pixels), {0, 1, 2, 4, 5, 6, 7, 8, 9})

    def test_2d_transpose_reverse_y_and_offset_apply_once(self):
        # Hand-written traversal: transpose+reverse-y gives [1,2,5,0,3,4];
        # offset one rotates it to [2,5,0,3,4,1].
        destinations = (2, 5, 0, 3, 4, 1)
        expansion = {(0, i): (address,) for i, address in enumerate(destinations)}
        fake = WledFake(count=6, matrix=(2, 3), mapping=[0, 1, 3, 2, 4, 5],
                        firmware="fixture-transpose-v1", expansion=expansion,
                        segments=[segment(stop=2, stopY=3, tp=True, rY=True, of=1)])
        geometry = dict(type="wled", led_count=6,
                        matrix=dict(width=2, height=3, map=[0, 1, 3, 2, 4, 5], source="ledmap"),
                        segments=[dict(id=0, start=0, stop=2, start_y=0, stop_y=3, grouping=1,
                            spacing=0, offset=1, reverse=False, mirror=False, reverse_y=True,
                            mirror_y=False, transpose=True)])
        evidence = WireEvidence(fake.info["ver"], revision(geometry), tuple(
            (0, i, (address,)) for i, address in enumerate(destinations)))
        layout = self.ready(fake, evidence)
        samples = tuple(Sample(p["id"], dict(hue=0 if p["id"] == "seg:0:0" else 120, sat=100))
                        for p in layout.path["points"])
        fixture_call(self.adapter, 'apply_colours', ColourFrame(0, PlaySettings(), samples, layout.revision))
        self.assertEqual({a for a, c in fake.pixels.items() if c == (255, 0, 0)}, {2})
        self.assertEqual(set(fake.pixels), set(range(6)))

    def test_nonrepresentable_native_group_mirror_never_guesses(self):
        fake = WledFake(count=12, segments=[segment(stop=12, grp=2, spc=1, mi=True)])
        adapter = fake.adapter()
        fixture_call(adapter, 'refresh', "layout")
        self.assertEqual(adapter.read_layout().reason, "not-supported")

    def test_1d_active_default_map_is_read_and_never_assumed_identity(self):
        for mapping, reason in (([0, 1, 2, 3], None), ([3, 2, 1, 0], "not-supported")):
            fake = WledFake(mapping=mapping)
            adapter = fake.adapter()
            fixture_call(adapter, 'refresh', "layout")
            self.assertEqual(adapter.read_layout().reason, reason)
            self.assertTrue(any(r[2] == "/ledmap.json" for r in fake.requests))
            self.assertEqual(adapter.capabilities().spatial, reason is None)

    def test_new_default_map_after_layout_refuses_before_output(self):
        self.ready()
        frame = self.frame()
        self.fake.mapping = dict(map=[3, 2, 1, 0])
        fixture_call(self.adapter, 'refresh', "layout", force=True)
        self.assertRefused("unsupported", lambda: fixture_call(self.adapter, 'apply_colours', frame))
        self.assertEqual(self.writes(), [])

    def test_2d_unknown_mirror_y_or_missing_active_map_refuses_spatial(self):
        for mode in ("mirror-y", "missing-map"):
            fake, evidence = matrix_fixture()
            if mode == "mirror-y": fake.state["seg"][0]["mY"] = True
            else: fake.mapping = None
            adapter = fake.adapter(evidence=evidence)
            fixture_call(adapter, 'refresh', "layout")
            self.assertEqual(adapter.read_layout().reason, "not-supported")
            self.assertFalse(adapter.capabilities().spatial)

    def test_layout_and_effect_list_expire_while_waiting_for_write_slot(self):
        self.ready()
        frame = self.frame()
        self.fake.clock.advance(self.adapter._layout.observed.mono+899-self.fake.clock().mono)
        fixture_call(self.adapter, 'refresh', "health")
        self.adapter.transport._next_http = self.adapter._layout.observed.mono + 900.1
        self.assertRefused("cache-stale", lambda: fixture_call(self.adapter, 'apply_colours', frame))
        self.assertEqual(self.writes(), [])
        # A fresh effect list is independent, but it too must remain fresh at
        # the final socket handoff after authoritative reads and budget wait.
        fixture_call(self.adapter, 'refresh', "effect-list")
        self.fake.clock.advance(self.adapter._effects.listed.mono+899-self.fake.clock().mono)
        fixture_call(self.adapter, 'refresh', "health")
        self.adapter.transport._next_http = self.adapter._effects.listed.mono + 900.1
        self.assertRefused("cache-stale", lambda: fixture_call(self.adapter, 'play_effect', "wled:1", PlaySettings()))
        self.assertEqual(self.writes(), [])

    def test_runtime_state_does_not_fabricate_readback_after_effect_select(self):
        fixture_call(self.adapter, 'refresh', "effect-list")
        fixture_call(self.adapter, 'refresh', "current")
        old = self.adapter.read_effects()
        fixture_call(self.adapter, 'play_effect', "wled:1", PlaySettings())
        self.assertEqual(self.adapter.read_effects(), old)
        fixture_call(self.adapter, 'refresh', "current", force=True)
        self.assertEqual(self.adapter.read_effects().current[0].effect.id, "wled:1")

    def test_unreachable_refresh_never_auto_resumes_previous_frame(self):
        self.ready()
        fixture_call(self.adapter, 'apply_colours', self.frame())
        before = len(self.writes())
        self.fake.offline = True
        fixture_call(self.adapter, 'refresh', "health", force=True)
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.fake.offline = False
        fixture_call(self.adapter, 'refresh', "health", force=True)
        self.assertEqual(len(self.writes()), before)
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_unreachable_wled_projects_device_unreachable_and_keeps_guards_closed(self):
        for previously_healthy in (False, True):
            with self.subTest(previously_healthy=previously_healthy):
                fake = WledFake()
                adapter = fake.adapter()
                if previously_healthy:
                    fixture_call(adapter, 'refresh', "health")
                fake.offline = True
                fixture_call(adapter, 'refresh', "health", force=True)
                truth = adapter.truth()
                self.assertEqual((truth.state, truth.reachable, truth.connection["blocked"]),
                                 ("offline", False, "device-unreachable"))
                self.assertFalse(adapter.observe().guard_known)
                self.assertRefused("device-unreachable", lambda: fixture_call(adapter, 'set_power', False))
                self.assertFalse(any(r[1] == "POST" for r in fake.requests))
                fake.offline = False
                fixture_call(adapter, 'refresh', "health", force=True)
                self.assertEqual(adapter.truth().state, "ready")
                adapter._obs = replace(adapter.observe(), guard_known=False)
                self.assertEqual(adapter.truth().connection["blocked"], "sync-unknown")
                self.assertRefused("sync-unknown", lambda: fixture_call(adapter, 'set_power', False))

    def test_fake_capture_lists_every_strip_group_and_matrix_point(self):
        matrix, evidence = matrix_fixture()
        for fake, wire in ((WledFake(), None), (grouped_strip(), None), (matrix, evidence)):
            with self.subTest(kind="matrix" if wire else "strip", count=fake.info["leds"]["count"]):
                layout = self.ready(fake, wire)
                expected = {p["id"] for p in layout.path["points"]}
                fixture_call(self.adapter, 'apply_colours', self.frame())
                captured = [p for e in fake.capture()["events"] if e["operation"] == "colour" for p in e["points"]]
                self.assertEqual(set(captured), expected)
                self.assertEqual(len(captured), len(expected))
                fake.events.clear()
                fixture_call(self.adapter, 'set_power', False)
                captured = [p for e in fake.capture()["events"] if e["operation"] == "off" for p in e["points"]]
                self.assertEqual(set(captured), expected)
                self.assertEqual(len(captured), len(expected))

    def test_matrix_invalid_dimensions_duplicate_map_and_bad_destination(self):
        for change in ("duplicate", "range", "short", "dimensions", "identity-race", "overlap"):
            fake, evidence = matrix_fixture()
            if change == "duplicate": fake.mapping["map"][1] = 0
            if change == "range": fake.mapping["map"][1] = 12
            if change == "short": fake.mapping["map"].pop()
            if change == "dimensions": fake.info["leds"]["matrix"]["w"] = True
            if change == "overlap": fake.state["seg"][1]["start"] = 1
            if change == "identity-race":
                def hook(method, path, body):
                    if path == "/ledmap.json": fake.state["ledmap"] = 1
                fake.hook = hook
            adapter = fake.adapter(evidence=evidence)
            fixture_call(adapter, 'refresh', "layout")
            self.assertEqual(adapter.read_layout().reason, "invalid-layout", change)
            self.assertFalse(adapter.capabilities().spatial)

    def test_invalid_segments_refuse_without_repair(self):
        for field, value in (("grp", 0), ("grp", True), ("spc", -1), ("rev", 1),
                             ("start", 4), ("stop", 5), ("stopY", 2)):
            fake = WledFake()
            fake.state["seg"][0][field] = value
            adapter = fake.adapter()
            fixture_call(adapter, 'refresh', "layout")
            self.assertEqual(adapter.read_layout().reason, "invalid-layout", field)
        for field in ("grp", "spc", "of", "rev", "mi"):
            fake = WledFake()
            fake.state["seg"][0].pop(field)
            adapter = fake.adapter()
            fixture_call(adapter, 'refresh', "layout")
            self.assertEqual(adapter.read_layout().reason, "invalid-layout", field)

    def test_layout_count_limit_does_not_disable_native_effects(self):
        fake = WledFake(count=1151)
        self.fake, self.adapter = fake, fake.adapter()
        fixture_call(self.adapter, 'refresh', "health")
        fixture_call(self.adapter, 'refresh', "layout")
        self.assertEqual(self.adapter.read_layout().reason, "size-limit")
        self.assertFalse(self.adapter.capabilities().spatial)
        self.assertRefused("layout-size-limit", lambda: fixture_call(self.adapter, 'apply_colours', ColourFrame(0, PlaySettings(), (Sample("seg:0:0", dict(ct=370)),))))
        fixture_call(self.adapter, 'refresh', "effect-list")
        fixture_call(self.adapter, 'play_effect', "wled:1", PlaySettings())
        self.assertTrue(self.writes())

    def test_grouping_can_make_large_physical_strip_fit(self):
        fake = WledFake(count=2000, segments=[segment(stop=2000, grp=4)])
        self.fake, self.adapter = fake, fake.adapter()
        fixture_call(self.adapter, 'refresh', "health")
        layout = self.ready()
        self.assertEqual(len(layout.path["points"]), 500)
        self.assertEqual(layout.geometry["led_count"], 2000)

    def test_small_device_json_buffer_refuses_complete_layout(self):
        fake = WledFake(count=100)
        adapter = fake.adapter(max_write_bytes=256)
        fixture_call(adapter, 'refresh', "layout")
        self.assertEqual(adapter.read_layout().reason, "size-limit")
        self.assertFalse(adapter.capabilities().spatial)
        self.assertFalse(any(r[1] == "POST" for r in fake.requests))

    def test_effect_catalogue_ids_duplicate_labels_and_current_none(self):
        fixture_call(self.adapter, 'refresh', "effect-list")
        fixture_call(self.adapter, 'refresh', "current")
        effects = self.adapter.read_effects()
        self.assertEqual([i.id for i in effects.items], ["wled:0", "wled:1", "wled:2", "wled:3"])
        self.assertEqual(effects.items[1].name, effects.items[2].name)
        self.assertEqual([(c.scope, c.effect) for c in effects.current], [("segment:0", None)])
        first = effects.revision
        self.fake.clock.advance(5)
        fixture_call(self.adapter, 'refresh', "current")
        self.assertEqual(self.adapter.read_effects().revision, first)

    def test_unknown_current_does_not_block_fresh_native_selection(self):
        fixture_call(self.adapter, 'refresh', "effect-list")
        self.fake.state["seg"][0]["fx"] = 500
        self.fake.clock.advance(10)
        fixture_call(self.adapter, 'refresh', "current")
        self.assertEqual(self.adapter.read_effects().reason, "unknown-current")
        self.assertEqual(self.adapter.read_effects().current, ())
        result = fixture_call(self.adapter, 'play_effect', "wled:2", PlaySettings())
        self.assertEqual(result["sent"]["effect"], dict(id="wled:2", name="Reference"))
        self.assertEqual(self.writes()[-1][3]["seg"][0]["fx"], 2)

    def test_effect_list_expiry_is_independent_of_current(self):
        fixture_call(self.adapter, 'refresh', "effect-list")
        listed = self.adapter._effects.listed.mono
        self.fake.clock.advance(listed+900-self.fake.clock().mono)
        fixture_call(self.adapter, 'refresh', "current")
        self.assertTrue(self.adapter._effects.list_valid(type(self.fake.clock())(0, listed+900)))
        self.assertFalse(self.adapter._effects.list_valid(type(self.fake.clock())(0, listed+900.0001)))
        self.assertEqual(self.adapter._effects.listed.mono, listed)
        self.assertRefused("cache-stale", lambda: fixture_call(self.adapter, 'play_effect', "wled:1", PlaySettings()))

    def test_effect_name_or_catalogue_limits_refuse_whole_list(self):
        for effects in (["x"*97], ["\u202eUnsafe"], ["\ud800"], ["Reference"]*513):
            self.fake.clock.advance(5)
            self.fake.effects = effects
            fixture_call(self.adapter, 'refresh', "effect-list")
            self.assertEqual((self.adapter.read_effects().status, self.adapter.read_effects().reason), ("unavailable", "size-limit"))
            self.assertFalse(self.adapter.capabilities().effects)

    def test_escaped_effect_envelope_limit(self):
        fake = WledFake(count=256, segments=[segment(i, i, i+1, fx=1) for i in range(256)])
        fake.effects = ["\""*96]*512
        adapter = fake.adapter()
        fixture_call(adapter, 'refresh', "health")
        fixture_call(adapter, 'refresh', "effect-list")
        self.assertNotEqual(adapter.read_effects().reason, "size-limit")  # list alone fits
        fixture_call(adapter, 'refresh', "current")
        self.assertEqual(adapter.read_effects().reason, "size-limit")  # complete answer does not
        self.assertFalse(adapter.capabilities().effects)

    def test_effect_lookup_rejects_names_unknown_ids_and_objects(self):
        fixture_call(self.adapter, 'refresh', "effect-list")
        for value in ("Reference", "wled:01", "wled:4", {"id": "wled:1", "name": "Reference"}):
            self.assertRefused("bad-request", lambda: fixture_call(self.adapter, 'play_effect', value, PlaySettings()))
        self.assertEqual(self.writes(), [])

    def test_only_owned_freezes_released_before_native_effect(self):
        self.ready()
        fixture_call(self.adapter, 'apply_colours', self.frame())
        fixture_call(self.adapter, 'refresh', "effect-list")
        fixture_call(self.adapter, 'play_effect', "wled:1", PlaySettings())
        self.assertIs(self.writes()[-1][3]["seg"][0]["frz"], False)
        self.assertFalse(self.fake.state["seg"][0]["frz"])
        fixture_call(self.adapter, 'play_effect', "wled:2", PlaySettings())
        self.assertNotIn("frz", self.writes()[-1][3]["seg"][0])

    def test_external_live_playlist_block_every_safe_look(self):
        for source in ("live", "playlist"):
            fake = WledFake()
            adapter = fake.adapter()
            fixture_call(adapter, 'refresh', "health")
            if source == "live": fake.info["live"] = True
            if source == "freeze": fake.state["seg"][0]["frz"] = True
            if source == "playlist": fake.state["pl"] = 2
            # Authoritative recheck catches ownership changes after health.
            self.assertRefused("syncing", lambda: fixture_call(adapter, 'set_power', False))
            self.assertFalse(any(r[1] == "POST" for r in fake.requests))

    def test_external_ordinary_change_cancels_complete_frame_without_repaint(self):
        self.ready()
        fixture_call(self.adapter, 'apply_colours', self.frame())
        before = len(self.writes())
        self.fake.state["bri"] = 40
        fixture_call(self.adapter, 'refresh', "health", force=True)
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertEqual(len(self.writes()), before)
        self.assertEqual(self.adapter.truth().state, "ready")
        self.assertEqual(self.adapter.last_end(), "foreign")
        self.assertRefused("unsupported", lambda: fixture_call(self.adapter, 'set_power', True, colour=dict(ct=370)))
        fixture_call(self.adapter, 'set_power', False)

    def test_listed_only_second_controller_never_driven(self):
        first, second = WledFake(light="strip-a"), WledFake(light="strip-b")
        a, b = first.adapter(), second.adapter(listed_only=True)
        for adapter in (a, b):
            for surface in ("health", "layout", "effect-list", "current"): fixture_call(adapter, 'refresh', surface)
        fixture_call(a, 'set_power', False)
        before = deepcopy(second.requests)
        for action in (b.pairing_start, lambda: fixture_call(b, 'set_power', False), lambda: fixture_call(b, 'set_power', True),
                       lambda: fixture_call(b, 'play_effect', "invalid", PlaySettings()),
                       lambda: fixture_call(b, 'apply_colours', None)):
            self.assertRefused("listed-only", action)
        self.assertEqual(second.requests, before)
        self.assertTrue(all(e.operation == "read" for e in second.events))
        self.assertFalse(any(b.capabilities().public()[k] for k in ("on_off", "colour", "effects", "spatial")))

    def test_frame_validation_happens_before_any_guard_or_write(self):
        self.ready()
        frame = self.frame()
        before = deepcopy(self.fake.requests)
        invalid = (replace(frame, phase=True), replace(frame, phase=1), replace(frame, phase=math.nan),
                   replace(frame, samples=()), replace(frame, samples=frame.samples[::-1]),
                   replace(frame, samples=frame.samples*501),
                   replace(frame, samples=(Sample(frame.samples[0].point, dict(hue=.01, sat=100)),)),
                   replace(frame, settings=replace(frame.settings, brightness=True)))
        for value in invalid:
            self.assertRefused("bad-request", lambda: fixture_call(self.adapter, 'apply_colours', value))
        self.assertRefused("cache-stale", lambda: fixture_call(self.adapter, 'apply_colours', replace(frame, layout_revision="0"*64)))
        self.assertEqual(self.fake.requests, before)

    def test_frame_digest_copy_brightness_once_and_instantaneous_pixels(self):
        self.ready()
        result = fixture_call(self.adapter, 'apply_colours', self.frame(brightness=50))
        sent = dict(result["sent"])
        digest = sent.pop("frame")
        self.assertEqual(digest, revision(dict(sent=sent, samples=result["samples"])))
        self.assertEqual(sent["confirmation"], "response")
        body = self.writes()[-1][3]
        self.assertEqual(body["bri"], 128)
        self.assertEqual(body["seg"][0]["bri"], 255)
        self.assertEqual(body["tt"], 0)
        self.assertIn("FF0000", body["seg"][0]["i"])
        result["samples"].clear()
        self.assertEqual(len(self.adapter.read_frame()["frame"]["samples"]), 4)

    def test_ct_profile_and_rgb_nearest_even(self):
        self.assertEqual(colour_rgb(dict(hue=0, sat=50)), (255, 128, 128))
        self.assertEqual(colour_rgb(dict(hue=120, sat=100)), (0, 255, 0))
        self.assertEqual(colour_rgb(dict(ct=370)), (255, 173, 89))
        self.assertEqual(colour_rgb(dict(ct=153)), (255, 249, 255))

    def test_power_and_default_look_do_not_need_layout_or_effect_cache(self):
        self.fake.state["seg"][0]["fx"] = 3
        fixture_call(self.adapter, 'set_power', True, colour=dict(ct=370))
        body = self.writes()[-1][3]
        self.assertEqual(body["bri"], round(200*255/254))
        self.assertEqual(body["tt"], 20)
        self.assertEqual(body["seg"][0]["fx"], 0)
        fixture_call(self.adapter, 'set_power', False)
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_global_power_refuses_new_unreviewed_active_segments(self):
        self.fake.state["seg"].append(segment(1, 4, 6))
        self.assertRefused("unsupported", lambda: fixture_call(self.adapter, 'set_power', False))
        self.assertEqual(self.writes(), [])

    def test_udp_notification_enabled_or_unknown_never_drives_other_controllers(self):
        for value in (dict(send=True), dict(send=0), {}, None):
            self.fake.state["udpn"] = value
            self.assertRefused("unsupported", lambda: fixture_call(self.adapter, 'set_power', False))
            self.assertEqual(self.writes(), [])
            self.assertFalse(self.adapter.capabilities().on_off)
            self.fake.state["udpn"] = dict(send=False)
            self.fake.clock.advance(5)
            fixture_call(self.adapter, 'refresh', "health")

    def test_unknown_freeze_or_playlist_guard_never_becomes_ready(self):
        for key in ("frz", "pl"):
            fake = WledFake()
            (fake.state["seg"][0] if key == "frz" else fake.state).pop(key)
            adapter = fake.adapter()
            fixture_call(adapter, 'refresh', "health")
            self.assertEqual(adapter.truth().connection["blocked"], "sync-unknown")
            self.assertFalse(adapter.truth().reachable)
            self.assertRefused("sync-unknown", lambda: fixture_call(adapter, 'set_power', False))

    def test_layout_geometry_change_invalidates_pinned_frame_before_write(self):
        self.ready()
        frame = self.frame()
        self.fake.state["seg"][0]["rev"] = True
        fixture_call(self.adapter, 'refresh', "health", force=True)
        self.assertRefused("unsupported", lambda: fixture_call(self.adapter, 'apply_colours', frame))
        self.assertEqual(self.writes(), [])

    def test_map_change_without_identity_change_is_rechecked_before_frame(self):
        fake, evidence = matrix_fixture()
        self.ready(fake, evidence)
        frame = self.frame()
        fake.mapping["map"][0], fake.mapping["map"][1] = fake.mapping["map"][1], fake.mapping["map"][0]
        fixture_call(self.adapter, 'refresh', "layout", force=True)
        self.assertRefused("unsupported", lambda: fixture_call(self.adapter, 'apply_colours', frame))
        self.assertEqual(self.writes(), [])

    def test_cancellation_before_handoff_and_after_response(self):
        self.ready()
        frame = self.frame()
        def before(method, path, body):
            if path == "/json/si": self.adapter.cancel()
        self.fake.clock.advance(10)
        self.fake.hook = before
        self.assertRefused("deadline-exceeded", lambda: fixture_call(self.adapter, 'apply_colours', frame))
        self.assertEqual(self.writes(), [])
        self.fake.hook = None
        def after(method, path, body):
            if method == "POST": self.adapter.cancel()
        self.fake.hook = after
        self.assertRefused("deadline-exceeded", lambda: fixture_call(self.adapter, 'apply_colours', frame))
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertEqual(self.adapter.dispatch_status().outcome, "accepted")
        self.assertTrue(self.adapter.dispatch_status().cancelled)
        self.assertEqual(self.adapter._owned_freezes, {0})
        self.fake.hook = None
        fixture_call(self.adapter, 'set_power', False)
        self.assertIs(self.writes()[-1][3]["seg"][0]["frz"], False)

    def test_cancellation_between_dispatch_and_publication_never_revives_frame(self):
        self.ready()
        dispatch = self.adapter._dispatch
        def finish_then_cancel(*args, **kwargs):
            result = dispatch(*args, **kwargs)
            self.adapter.cancel()
            return result
        with patch.object(self.adapter, "_dispatch", side_effect=finish_then_cancel):
            self.assertRefused("deadline-exceeded", lambda: fixture_call(self.adapter, 'apply_colours', self.frame()))
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_matrix_dimensions_change_refuses_cached_layout_before_write(self):
        fake, evidence = matrix_fixture()
        self.ready(fake, evidence)
        frame = self.frame()
        fake.info["leds"]["matrix"] = dict(w=3, h=4)
        fixture_call(self.adapter, 'refresh', "health", force=True)
        self.assertRefused("unsupported", lambda: fixture_call(self.adapter, 'apply_colours', frame))
        self.assertEqual(self.writes(), [])

    def test_timeout_before_or_after_write_is_quarantined_without_replay(self):
        for fault in ("timeout-before-write", "timeout-after-write"):
            fake = WledFake()
            self.ready(fake)
            fake.fault = fault
            self.assertRefused("ambiguous-command", lambda: fixture_call(self.adapter, 'apply_colours', self.frame()))
            self.assertIsNone(self.adapter.read_frame()["frame"])
            self.assertTrue(self.adapter.observe().ambiguous)
            self.assertEqual(len(self.writes()), 1)

    def test_power_preparation_partial_batch_never_publishes(self):
        self.ready()
        self.fake.state["on"] = False
        fixture_call(self.adapter, 'refresh', "health", force=True)
        posts = []
        def hook(method, path, body):
            if method == "POST":
                posts.append(body)
                if len(posts) == 2: self.fake.fault = "timeout-before-write"
        self.fake.hook = hook
        self.assertRefused("ambiguous-command", lambda: fixture_call(self.adapter, 'apply_colours', self.frame()))
        self.assertNotIn("i", posts[0]["seg"][0])
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertTrue(self.adapter.observe().ambiguous)

    def test_health_failure_preserves_auth_and_last_complete_layout(self):
        layout = self.ready()
        self.fake.clock.advance(5)
        self.fake.offline = True
        fixture_call(self.adapter, 'refresh', "layout", force=True)
        detail = self.adapter.read_layout()
        self.assertEqual((detail.status, detail.reason, detail.revision), ("stale", "device-unreachable", layout.revision))
        self.assertTrue(self.adapter.truth().paired)
        self.assertFalse(self.adapter.truth().reachable)

    def test_failed_authoritative_dispatch_read_revokes_reachability(self):
        self.fake.offline = True
        self.assertRefused("device-unreachable", lambda: fixture_call(self.adapter, 'set_power', False))
        self.assertFalse(self.adapter.truth().reachable)
        self.assertTrue(self.adapter.truth().paired)
        self.assertEqual(self.writes(), [])

    def test_polls_coalesce_without_renewing_success_times(self):
        fixture_call(self.adapter, 'refresh', "effect-list")
        fixture_call(self.adapter, 'refresh', "current")
        before = len(self.fake.requests)
        observed = self.adapter.read_effects().observed_at
        listed = self.adapter._effects.listed
        for _ in range(5):
            fixture_call(self.adapter, 'refresh', "health")
            fixture_call(self.adapter, 'refresh', "current")
        self.assertEqual(len(self.fake.requests), before)
        self.assertEqual(self.adapter.read_effects().observed_at, observed)
        self.assertEqual(self.adapter._effects.listed, listed)

    def test_monotonic_layout_expiry_and_exact_inclusive_boundary(self):
        layout = self.ready()
        observed = self.adapter._layout.observed
        self.fake.clock.wall += 100000
        at = type(observed)(self.fake.clock.wall, observed.mono+900)
        self.assertEqual(self.adapter.read_layout(at=at).status, "ready")
        self.assertEqual(self.adapter.read_layout(at=replace(at, mono=at.mono+.0001)).status, "stale")
        self.assertEqual(self.adapter.read_layout(at=at).revision, layout.revision)

    def test_safe_capture_and_sanitized_transport_errors(self):
        def fail(*args, **kwargs):
            raise RuntimeError("synthetic-private-diagnostic")
        transport = WledTransport(fail, clock=self.fake.clock, wait=self.fake.clock.advance)
        adapter = WledAdapter(AdapterConfig("strip", "wled"), transport=transport)
        fixture_call(adapter, 'refresh', "health")
        public = json.dumps(dict(truth=as_public(adapter.truth()), layout=adapter.read_layout().envelope("strip"), capture=self.fake.capture()))
        self.assertNotIn("synthetic-private-diagnostic", public)
        for event in self.fake.capture()["events"]:
            self.assertEqual(set(event), {"light", "operation", "at", "points"})

    def test_cancellation_during_validation_fences_unsent_frame(self):
        self.ready()
        publish = self.adapter._publish
        def validation(*args, **kwargs):
            self.adapter.cancel()
            return publish(*args, **kwargs)
        with patch.object(self.adapter, "_publish", side_effect=validation):
            self.assertRefused("deadline-exceeded", lambda: fixture_call(self.adapter, 'apply_colours', self.frame()))
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.adapter.dispatch_status().outcome, "not-sent")
        self.assertTrue(self.adapter.dispatch_status().cancelled)
        self.assertFalse(self.adapter.observe().ambiguous)

    def test_network_io_holds_no_cache_lock_and_cancel_finishes_before_ack(self):
        self.ready()
        frame = self.frame()
        entered, release, read_done = threading.Event(), threading.Event(), threading.Event()
        errors = []
        def hook(method, path, body):
            if method == "POST":
                entered.set()
                if not release.wait(5):
                    raise AssertionError("barrier timed out")
        def write():
            try:
                fixture_call(self.adapter, 'apply_colours', frame)
            except AdapterError as error:
                errors.append(error.word)
        def passive():
            self.adapter.observe()
            self.adapter.read_layout()
            self.adapter.read_frame()
            self.adapter.cancel()
            read_done.set()
        self.fake.hook = hook
        writer = threading.Thread(target=write)
        reader = threading.Thread(target=passive)
        writer.start()
        try:
            self.assertTrue(entered.wait(5))
            reader.start()
            self.assertTrue(read_done.wait(5))
            self.assertFalse(release.is_set())
        finally:
            release.set()
            writer.join(5)
            if reader.ident is not None:
                reader.join(5)
        self.assertFalse(writer.is_alive())
        self.assertFalse(reader.is_alive())
        self.assertEqual(errors, ["deadline-exceeded"])
        self.assertEqual(self.adapter._owned_freezes, {0})
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_busy_health_poll_during_frame_is_skipped_without_false_ambiguity(self):
        self.ready()
        before = self.adapter.observe()
        cached = self.adapter.read_layout()
        def hook(method, path, body):
            if method == "POST":
                fixture_call(self.adapter, 'refresh', "health", force=True)
                fixture_call(self.adapter, 'refresh', "layout", force=True)
                self.assertEqual(self.adapter.observe(), before)
                self.assertEqual(self.adapter.read_layout(), cached)
        self.fake.hook = hook
        fixture_call(self.adapter, 'apply_colours', self.frame())
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertIsNotNone(self.adapter.read_frame()["frame"])
        self.fake.hook = None
        fixture_call(self.adapter, 'set_power', False)
        self.assertFalse(self.adapter.observe().ambiguous)

    def test_skipped_poll_does_not_extend_health_or_count_backoff_failure(self):
        before = self.adapter.observe()
        self.fake.clock.advance(30.0001)
        with self.adapter.transport.operation():
            fixture_call(self.adapter, 'refresh', "health")
            self.assertEqual(self.adapter.observe(), before)
            self.assertEqual(self.adapter.transport._failures, 0)
        self.assertFalse(self.adapter.truth().reachable)
        self.assertRefused("device-unreachable", lambda: fixture_call(self.adapter, 'set_power', False))

    def test_buffer_and_parse_application_refusals_are_definite(self):
        for fault in ("reject-buffer", "reject-json"):
            self.ready(WledFake())
            self.fake.fault = fault
            self.assertRefused("device-unreachable", lambda: fixture_call(self.adapter, 'apply_colours', self.frame()))
            self.assertEqual(self.adapter.dispatch_status().outcome, "definitely-rejected")
            self.assertFalse(self.adapter.observe().ambiguous)
            self.assertTrue(self.adapter.truth().reachable)
            self.assertEqual(self.fake.pixels, {})
            self.fake.fault = None
            fixture_call(self.adapter, 'set_power', False)

    def test_known_partial_rejected_second_component_does_not_quarantine(self):
        self.ready()
        self.fake.state["on"] = False
        fixture_call(self.adapter, 'refresh', "health", force=True)
        def hook(method, path, body):
            if method == "POST" and "i" in body["seg"][0]:
                self.fake.fault = "reject-json"
        self.fake.hook = hook
        self.assertRefused("device-unreachable", lambda: fixture_call(self.adapter, 'apply_colours', self.frame()))
        result = self.adapter.dispatch_status()
        self.assertEqual((result.outcome, result.components), ("known-partial", ("accepted", "definitely-rejected")))
        self.assertTrue(result.cancelled)
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.fake.fault = self.fake.hook = None
        fixture_call(self.adapter, 'set_power', False)

    def test_known_partial_cancel_after_preparation_accounts_for_acceptance(self):
        self.ready()
        self.fake.state["on"] = False
        fixture_call(self.adapter, 'refresh', "health", force=True)
        def hook(method, path, body):
            if method == "POST":
                self.adapter.cancel()
        self.fake.hook = hook
        self.assertRefused("deadline-exceeded", lambda: fixture_call(self.adapter, 'apply_colours', self.frame()))
        self.assertEqual(self.adapter.dispatch_status().outcome, "known-partial")
        self.assertEqual(self.adapter.dispatch_status().components, ("accepted",))
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertEqual(len(self.writes()), 1)
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_connect_proof_not_sent_and_generic_failure_uncertain(self):
        self.ready()
        self.fake.fault = "connect-before-send"
        self.assertRefused("device-unreachable", lambda: fixture_call(self.adapter, 'apply_colours', self.frame()))
        self.assertEqual(self.adapter.dispatch_status().outcome, "not-sent")
        self.assertFalse(self.adapter.observe().ambiguous)
        self.fake.fault = "timeout-before-write"
        self.assertRefused("ambiguous-command", lambda: fixture_call(self.adapter, 'apply_colours', self.frame()))
        self.assertEqual(self.adapter.dispatch_status().outcome, "uncertain")
        self.assertTrue(self.adapter.dispatch_status().cancelled)

    def test_reconcile_requires_completion_proof_and_full_wled_evidence(self):
        self.ready()
        self.fake.pending_writes = True
        self.fake.fault = "timeout-after-write"
        self.assertRefused("ambiguous-command", lambda: fixture_call(self.adapter, 'apply_colours', self.frame()))
        pending = self.adapter.dispatch_status()
        self.assertEqual((pending.segments, pending.route, pending.writes), ((0,), "direct", (1,)))
        self.fake.fault = None
        before = len(self.fake.requests)
        self.adapter.cancel()
        self.assertFalse(fixture_call(self.adapter, 'reconcile', epoch=pending.epoch))
        self.assertEqual(len(self.fake.requests), before)
        self.assertTrue(self.adapter.observe().ambiguous)
        # Unrelated catalogue/layout success does not reconcile.
        fixture_call(self.adapter, 'refresh', "effect-list", force=True)
        fixture_call(self.adapter, 'refresh', "layout", force=True)
        self.assertTrue(self.adapter.observe().ambiguous)
        self.fake.pending_writes = False
        # All writes are terminal, but incomplete ownership/control evidence
        # and a malformed map must still keep the epoch quarantined.
        for where, key in ((self.fake.info, "live"), (self.fake.state, "bri"),
                           (self.fake.state["seg"][0], "fx"), (self.fake.state["seg"][0], "frz"),
                           (self.fake.state["seg"][0], "col")):
            old = where.pop(key)
            self.assertFalse(fixture_call(self.adapter, 'reconcile', epoch=pending.epoch))
            self.assertTrue(self.adapter.observe().ambiguous)
            where[key] = old
        self.fake.mapping = dict(map=[3, 2, 1, 0])
        self.assertFalse(fixture_call(self.adapter, 'reconcile', epoch=pending.epoch))
        self.fake.mapping = None
        # A different observed result qualifies; it never becomes a receipt.
        self.fake.state["bri"] = 22
        self.adapter._current = lambda: False  # cancelled controller generation
        self.assertTrue(fixture_call(self.adapter, 'reconcile', epoch=pending.epoch))
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertEqual(self.adapter._state["bri"], 22)
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(self.adapter.truth().state, "ready")
        self.adapter._current = lambda: True
        fixture_call(self.adapter, 'set_power', False)

    def test_restart_reinjects_quarantine_without_clearing_or_replaying(self):
        self.ready()
        self.fake.fault = "timeout-after-write"
        self.assertRefused("ambiguous-command", lambda: fixture_call(self.adapter, 'apply_colours', self.frame()))
        pending = self.adapter.quarantine_status()
        self.fake.fault = None
        self.fake.pending_writes = True
        restored = self.fake.adapter(quarantine=pending)
        self.assertEqual(restored.quarantine_status(), pending)
        self.assertTrue(restored.observe().ambiguous)
        self.assertFalse(fixture_call(restored, 'reconcile'))
        self.assertIsNone(restored.read_frame()["frame"])
        self.assertEqual(len(self.writes()), 1)
        self.assertRefused("bad-request", lambda: self.fake.adapter(quarantine=pending, binding_id="changed-target"))
        other = WledFake(light="other-strip")
        self.assertRefused("bad-request", lambda: other.adapter(quarantine=pending))
        self.fake.pending_writes = False
        self.assertTrue(fixture_call(restored, 'reconcile'))
        self.assertIsNone(restored.quarantine_status())
        self.assertFalse(restored.observe().ambiguous)
        self.assertIsNone(restored.read_frame()["frame"])
        self.assertEqual(len(self.writes()), 1)
        fixture_call(restored, 'set_power', False)
        self.assertGreater(restored.dispatch_status().writes[0], pending.writes[-1])

    def test_reconciliation_map_identity_race_cannot_clear_epoch(self):
        fake, evidence = matrix_fixture()
        self.ready(fake, evidence)
        fake.fault = "timeout-after-write"
        self.assertRefused("ambiguous-command", lambda: fixture_call(self.adapter, 'apply_colours', self.frame()))
        fake.fault = None
        def hook(method, path, body):
            if path == "/ledmap.json":
                fake.state["ledmap"] = 1
        fake.hook = hook
        self.assertFalse(fixture_call(self.adapter, 'reconcile'))
        self.assertTrue(self.adapter.observe().ambiguous)

    def test_response_serialization_cannot_publish_past_three_seconds(self):
        self.ready()
        publish = self.adapter._publish
        calls = []
        def delayed_publication(*args, **kwargs):
            calls.append(None)
            if len(calls) == 2:
                self.fake.clock.advance(3)
            return publish(*args, **kwargs)
        with patch.object(self.adapter, "_publish", side_effect=delayed_publication):
            self.assertRefused("deadline-exceeded", lambda: fixture_call(self.adapter, 'apply_colours', self.frame()))
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertEqual(self.adapter.dispatch_status().outcome, "accepted")
        self.assertTrue(self.adapter.dispatch_status().cancelled)
        self.assertFalse(self.adapter.observe().ambiguous)

    def test_old_reconciliation_epoch_never_clears_new_uncertainty(self):
        self.ready()
        for _ in range(2):
            self.adapter.cancel()  # controller starts a new run after recovery
            self.fake.fault = "timeout-after-write"
            self.assertRefused("ambiguous-command", lambda: fixture_call(self.adapter, 'apply_colours', self.frame()))
            pending = self.adapter.dispatch_status()
            self.fake.fault = None
            if pending.epoch == 1:
                self.assertTrue(fixture_call(self.adapter, 'reconcile', epoch=1))
        before = len(self.fake.requests)
        self.assertFalse(fixture_call(self.adapter, 'reconcile', epoch=1))
        self.assertEqual(len(self.fake.requests), before)
        self.assertTrue(self.adapter.observe().ambiguous)
        def newer_epoch(method, path, body):
            if path == "/json/si":
                with self.adapter._snapshot_lock:
                    self.adapter._epoch += 1
                    self.adapter._quarantine = replace(self.adapter._quarantine, epoch=self.adapter._epoch)
        self.fake.hook = newer_epoch
        self.assertFalse(fixture_call(self.adapter, 'reconcile', epoch=2))
        self.assertTrue(self.adapter.observe().ambiguous)

    def test_no_ordering_binding_never_treats_a_later_read_as_reconciliation(self):
        self.ready()
        self.adapter.transport._writes_settled = None
        self.fake.fault = "timeout-after-write"
        self.assertRefused("ambiguous-command", lambda: fixture_call(self.adapter, 'apply_colours', self.frame()))
        self.fake.fault = None
        self.fake.clock.advance(3600)
        self.assertFalse(fixture_call(self.adapter, 'reconcile'))
        self.assertTrue(self.adapter.observe().ambiguous)
        self.assertRefused("ambiguous-command", lambda: fixture_call(self.adapter, 'set_power', False))

    def test_stop_cancels_even_when_sync_or_quarantine_refuses_look(self):
        self.ready()
        fixture_call(self.adapter, 'apply_colours', self.frame())
        self.fake.info["live"] = True
        fixture_call(self.adapter, 'refresh', "health", force=True)
        generation = self.adapter._generation
        self.assertRefused("syncing", lambda: fixture_call(self.adapter, 'set_power', False))
        self.assertGreater(self.adapter._generation, generation)
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertEqual(len(self.writes()), 1)

    def test_restart_unknown_freeze_is_foreign_static_and_fresh_start_works(self):
        self.ready()
        fixture_call(self.adapter, 'apply_colours', self.frame())
        self.adapter = self.fake.adapter()  # process-local ownership lost
        fixture_call(self.adapter, 'refresh', "health")
        self.assertEqual(self.adapter.truth().state, "ready")
        self.assertEqual(self.adapter.last_end(), "foreign")
        fixture_call(self.adapter, 'refresh', "effect-list")
        self.assertRefused("unsupported", lambda: fixture_call(self.adapter, 'play_effect', "wled:1", PlaySettings()))
        self.assertRefused("unsupported", lambda: fixture_call(self.adapter, 'set_power', True, colour=dict(ct=370)))
        fixture_call(self.adapter, 'set_power', False)
        self.assertNotIn("frz", self.writes()[-1][3]["seg"][0])
        fixture_call(self.adapter, 'refresh', "layout")
        fixture_call(self.adapter, 'apply_colours', self.frame())
        fixture_call(self.adapter, 'set_power', True, colour=dict(ct=370))
        self.assertIs(self.writes()[-1][3]["seg"][0]["frz"], False)
        self.assertFalse(self.adapter.observe().external_sync)

    def test_explicit_brightness_changes_observe_power_within_shared_budget(self):
        self.ready()
        start = self.fake.clock().mono
        self.fake.requests.clear()
        observed = self.adapter.observe().direct_health
        for n in range(21):
            due = start + n
            self.fake.clock.advance(max(0, due-self.fake.clock().mono))
            fixture_call(self.adapter, 'apply_colours', self.frame(brightness=50 if n % 2 else 80))
        writes = self.writes()
        self.assertEqual(len(writes), 21)
        self.assertTrue(all("i" in r[3]["seg"][0] for r in writes))
        reads = [r for r in self.fake.requests if r[1] == "GET"]
        self.assertTrue(all(r[2] == "/json/si" for r in reads))
        self.assertEqual(len(reads), 20)
        self.assertTrue(all(b[0]-a[0] >= 1 for a, b in zip(writes, writes[1:])))
        self.assertTrue(all(b[0]-a[0] >= .5 for a, b in zip(self.fake.requests, self.fake.requests[1:])))
        self.assertTrue(all(b-a <= 10 for a, b in zip([observed] + [r[0] for r in reads], [r[0] for r in reads])))
        self.assertLessEqual(self.fake.clock().mono-start, 21)

    def test_bulk_floor_independent_of_http_read_cost(self):
        self.ready()
        fixture_call(self.adapter, 'apply_colours', self.frame())
        fixture_call(self.adapter, 'apply_colours', self.frame())
        times = [r[0] for r in self.writes()]
        self.assertEqual(times[1]-times[0], 1)
        self.assertEqual(len(self.writes()), 2)

    def test_steady_frames_preserve_person_power_brightness_and_segment_changes(self):
        for field in ("on", "bri", "segment-on", "segment-bri", "effect"):
            with self.subTest(field=field):
                self.ready(WledFake())
                frame = self.frame(brightness=80)
                fixture_call(self.adapter, 'apply_colours', frame)
                if field == "on": self.fake.state["on"] = False
                if field == "bri": self.fake.state["bri"] = 40
                if field == "segment-on": self.fake.state["seg"][0]["on"] = False
                if field == "segment-bri": self.fake.state["seg"][0]["bri"] = 40
                if field == "effect": self.fake.state["seg"][0].update(frz=False, fx=3)
                # The frame-before-poll interleaving from the independent gate.
                for _ in range(3):
                    self.fake.clock.advance(1)
                    fixture_call(self.adapter, 'apply_colours', frame)
                    self.assertEqual(set(self.writes()[-1][3]), {"seg"})
                    self.assertEqual(set(self.writes()[-1][3]["seg"][0]), {"id", "i"})
                if field == "on": self.assertFalse(self.fake.state["on"])
                if field == "bri": self.assertEqual(self.fake.state["bri"], 40)
                if field == "segment-on": self.assertFalse(self.fake.state["seg"][0]["on"])
                if field == "segment-bri": self.assertEqual(self.fake.state["seg"][0]["bri"], 40)
                self.fake.clock.advance(10)
                before = len(self.writes())
                fixture_call(self.adapter, 'refresh', "health")
                self.assertEqual(self.adapter.last_end(), "foreign")
                self.assertIsNone(self.adapter.read_frame()["frame"])
                self.assertEqual(len(self.writes()), before)
                # Queued frames of the ended run must never become initial
                # intents, including frames carrying a brightness change.
                for brightness in (80, 50, 80):
                    self.assertRefused("deadline-exceeded", lambda: fixture_call(self.adapter, 'apply_colours',
                        replace(frame, settings=replace(frame.settings, brightness=brightness))))
                    self.assertEqual(len(self.writes()), before)
                self.adapter.cancel()  # explicit controller new run
                fixture_call(self.adapter, 'apply_colours', frame)
                self.assertTrue(self.fake.state["on"])

    def test_health_failure_latches_end_after_health_recovers(self):
        self.ready()
        frame = self.frame()
        fixture_call(self.adapter, 'apply_colours', frame)
        before = len(self.writes())
        self.fake.offline = True
        fixture_call(self.adapter, 'refresh', "health", force=True)
        self.fake.offline = False
        fixture_call(self.adapter, 'refresh', "health", force=True)
        self.assertEqual(self.adapter.truth().state, "ready")
        for _ in range(3):
            self.assertRefused("deadline-exceeded", lambda: fixture_call(self.adapter, 'apply_colours', frame))
        self.assertEqual(len(self.writes()), before)
        self.adapter.cancel()
        fixture_call(self.adapter, 'apply_colours', frame)

    def test_accepted_but_late_frame_latches_end(self):
        self.ready()
        frame = self.frame()
        def late(method, path, body):
            if method == "POST":
                self.fake.clock.advance(3)
        self.fake.hook = late
        self.assertRefused("deadline-exceeded", lambda: fixture_call(self.adapter, 'apply_colours', frame))
        self.fake.hook = None
        self.assertEqual(self.adapter.dispatch_status().outcome, "accepted")
        self.assertIsNone(self.adapter.read_frame()["frame"])
        before = len(self.writes())
        self.assertRefused("deadline-exceeded", lambda: fixture_call(self.adapter, 'apply_colours', frame))
        self.assertEqual(len(self.writes()), before)
        self.adapter.cancel()
        fixture_call(self.adapter, 'apply_colours', frame)

    def test_known_partial_latches_end_until_controller_new_run(self):
        self.ready()
        self.fake.state["on"] = False
        fixture_call(self.adapter, 'refresh', "health", force=True)
        frame = self.frame()
        posts = []
        def reject_pixels(method, path, body):
            if method == "POST":
                posts.append(body)
                if len(posts) == 2:
                    self.fake.fault = "reject-buffer"
        self.fake.hook = reject_pixels
        self.assertRefused("device-unreachable", lambda: fixture_call(self.adapter, 'apply_colours', frame))
        self.fake.hook, self.fake.fault = None, None
        self.assertEqual(self.adapter.dispatch_status().outcome, "known-partial")
        self.assertFalse(self.adapter.observe().ambiguous)
        before = len(self.writes())
        self.assertRefused("deadline-exceeded", lambda: fixture_call(self.adapter, 'apply_colours', frame))
        self.assertEqual(len(self.writes()), before)
        self.adapter.cancel()
        fixture_call(self.adapter, 'apply_colours', frame)

    def test_brightness_change_observes_off_before_implicit_power_on(self):
        self.ready()
        fixture_call(self.adapter, 'apply_colours', self.frame(brightness=80))
        self.fake.state["on"] = False
        before = len(self.writes())
        self.assertRefused("deadline-exceeded", lambda: fixture_call(self.adapter, 'apply_colours', self.frame(brightness=50)))
        self.assertFalse(self.fake.state["on"])
        self.assertEqual(len(self.writes()), before)
        self.assertRefused("deadline-exceeded", lambda: fixture_call(self.adapter, 'apply_colours', self.frame(brightness=50)))

    def test_fake_models_brightness_implied_power_on(self):
        self.fake.state["on"] = False
        self.fake._write(dict(bri=128, seg=[dict(id=0, on=False)]))
        self.assertTrue(self.fake.state["on"])

    def test_steady_brightness_retains_one_frame_request_and_health_budget(self):
        self.ready()
        start = self.fake.clock().mono
        self.fake.requests.clear()
        for n in range(21):
            self.fake.clock.advance(max(0, start+n-self.fake.clock().mono))
            fixture_call(self.adapter, 'apply_colours', self.frame(brightness=80))
        self.assertEqual(len(self.writes()), 21)
        reads = [r for r in self.fake.requests if r[1] == "GET"]
        self.assertEqual(len(reads), 2)
        self.assertTrue(all(b[0]-a[0] >= .5 for a, b in zip(self.fake.requests, self.fake.requests[1:])))

    def test_invalid_layout_refuses_spatial_start_as_400_unsupported(self):
        self.ready()
        frame = self.frame()
        self.fake.state["seg"][0]["stop"] = self.fake.info["leds"]["count"]+1
        fixture_call(self.adapter, 'refresh', "layout", force=True)
        self.assertEqual(self.adapter.read_layout().reason, "invalid-layout")
        self.assertFalse(self.adapter.capabilities().spatial)
        with self.assertRaises(AdapterError) as caught:
            fixture_call(self.adapter, 'apply_colours', frame)
        self.assertEqual((caught.exception.status, caught.exception.word), (400, "unsupported"))
        fixture_call(self.adapter, 'set_power', False)

    def test_off_preserves_master_and_segment_brightness(self):
        self.fake.state["bri"] = 71
        self.fake.state["seg"][0]["bri"] = 93
        fixture_call(self.adapter, 'refresh', "health", force=True)
        fixture_call(self.adapter, 'set_power', False)
        body = self.writes()[-1][3]
        self.assertNotIn("bri", body)
        self.assertNotIn("bri", body["seg"][0])
        self.assertEqual(self.fake.state["bri"], 71)
        self.assertEqual(self.fake.state["seg"][0]["bri"], 93)
        self.assertFalse(self.fake.state["on"])

    def test_2d_only_effects_filtered_for_strip_and_kept_for_matrix(self):
        # Pin IDs against the 0.15.3 FX.h/FX.cpp table; labels are irrelevant.
        two_d = {114, *range(118, 128), 139, 146, 149, 150, 152, 153, 154, 160, 162,
                 164, 165, 166, 167, 168, *range(172, 179), 180, 181, 182, 183, 186}
        for matrix in (None, (2, 2)):
            fake = WledFake(matrix=matrix, segments=[segment(stop=2, stopY=2)] if matrix else None)
            fake.effects = ["Reference"]*187
            adapter = fake.adapter()
            fixture_call(adapter, 'refresh', "health")
            fixture_call(adapter, 'refresh', "effect-list")
            ids = {int(ref.id[5:]) for ref in adapter.read_effects().items}
            self.assertEqual(ids, set(range(187)) if matrix else set(range(187))-two_d)
            if not matrix:
                self.assertRefused("bad-request", lambda: fixture_call(adapter, 'play_effect', "wled:114", PlaySettings()))

    def test_alternate_build_capacity_does_not_authorize_0153_pixel_codec(self):
        fake = grouped_strip()
        fake.info["ver"] = "0.16.0"
        adapter = fake.adapter(build_firmware="0.16.0")
        fixture_call(adapter, 'refresh', "health")
        self.assertEqual(adapter.truth().state, "ready")
        self.assertGreater(adapter.transport.capacity(fake.info), 0)
        fixture_call(adapter, 'refresh', "layout")
        self.assertEqual(adapter.read_layout().reason, "not-supported")
        self.assertFalse(adapter.capabilities().spatial)
        # An independently reviewed expansion still permits that build.
        seg = dict(id=0, start=0, stop=11, start_y=0, stop_y=1, grouping=2, spacing=1,
                   offset=0, reverse=False, mirror=True, reverse_y=False, mirror_y=False, transpose=False)
        geometry = dict(type="wled", led_count=11, matrix=None, segments=[seg])
        evidence = WireEvidence("0.16.0", revision(geometry), ((0, 0, (0, 1, 9, 10)), (0, 1, (3, 4, 6, 7))))
        adapter.evidence = evidence
        fixture_call(adapter, 'refresh', "layout", force=True)
        self.assertEqual(adapter.read_layout().status, "ready")

    def test_observed_1d_change_withdraws_2d_modes_without_renewing_catalogue(self):
        fake = WledFake(matrix=(2, 2), segments=[segment(stop=2, stopY=2)])
        fake.effects = ["Reference"]*187
        adapter = fake.adapter()
        fixture_call(adapter, 'refresh', "health")
        fixture_call(adapter, 'refresh', "effect-list")
        listed = adapter._effects.listed
        self.assertIn("wled:114", {ref.id for ref in adapter.read_effects().items})
        fake.state["seg"][0]["stopY"] = 1
        fixture_call(adapter, 'refresh', "health", force=True)
        self.assertNotIn("wled:114", {ref.id for ref in adapter.read_effects().items})
        self.assertEqual(adapter._effects.listed, listed)
        self.assertRefused("bad-request", lambda: fixture_call(adapter, 'play_effect', "wled:114", PlaySettings()))

    def test_only_explicit_brightness_change_adds_master_brightness(self):
        self.ready()
        fixture_call(self.adapter, 'apply_colours', self.frame(brightness=80))
        fixture_call(self.adapter, 'apply_colours', self.frame(brightness=50))
        body = self.writes()[-1][3]
        self.assertEqual(set(body), {"bri", "seg"})
        self.assertEqual(body["bri"], 128)
        self.assertEqual(set(body["seg"][0]), {"id", "i"})

    def test_primary_colour_write_preserves_independently_observed_secondary_slots(self):
        self.fake.state["seg"][0]["col"] = [[255, 255, 255], [10, 20, 30], [40, 50, 60]]
        fixture_call(self.adapter, 'refresh', "health", force=True)
        fixture_call(self.adapter, 'set_power', True, colour=dict(hue=0, sat=100))
        self.assertEqual(self.fake.state["seg"][0]["col"], [[255, 0, 0], [10, 20, 30], [40, 50, 60]])
        self.fake.clock.advance(10)
        fixture_call(self.adapter, 'refresh', "health")
        self.assertIsNone(self.adapter.last_end())
        self.assertTrue(self.adapter._matches({"seg": [{"id": 0, "col": [[255, 0, 0]]}]}, self.fake.state))

    def test_unfreeze_seen_by_health_ends_run_without_restoration(self):
        self.ready()
        fixture_call(self.adapter, 'apply_colours', self.frame())
        self.fake.state["seg"][0]["frz"] = False
        before = len(self.writes())
        self.fake.clock.advance(10)
        fixture_call(self.adapter, 'refresh', "health")
        self.assertEqual(self.adapter.last_end(), "foreign")
        self.assertEqual(len(self.writes()), before)
        self.assertFalse(self.fake.state["seg"][0]["frz"])

    def test_malformed_write_replies_unknown_errors_and_throttles_are_uncertain(self):
        for reply in ({}, {"success": False}, {"success": 1}, {"success": True, "extra": 1},
                      b"garbage", {"error": 42}, {"error": 3, "extra": 1}, "throttle"):
            with self.subTest(reply=reply):
                self.ready(WledFake())
                request = self.adapter.transport._request
                def malformed(method, *args, **kwargs):
                    if method == "POST":
                        if reply == "throttle": raise WledThrottle(2)
                        return reply
                    return request(method, *args, **kwargs)
                self.adapter.transport._request = malformed
                self.assertRefused("ambiguous-command", lambda: fixture_call(self.adapter, 'apply_colours', self.frame()))
                self.assertEqual(self.adapter.dispatch_status().outcome, "uncertain")
                self.assertTrue(self.adapter.observe().ambiguous)
                self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_all_reviewed_esp32_builds_and_unknown_capacity_projection(self):
        for chip in ("ESP32-S3", "ESP32-C3", "ESP32-C2", "ESP32-C6"):
            with self.subTest(chip=chip):
                self.ready(WledFake(chip=chip))
                self.assertEqual(document_capacity(self.fake.info), 32767)
                self.assertTrue(self.adapter.capabilities().on_off)
                fixture_call(self.adapter, 'apply_colours', self.frame())
                fixture_call(self.adapter, 'set_power', False)
        fake = WledFake(chip="unknown")
        adapter = fake.adapter()
        fixture_call(adapter, 'refresh', "health")
        fixture_call(adapter, 'refresh', "layout")
        self.assertNotEqual(adapter.truth().state, "ready")
        self.assertFalse(adapter.capabilities().on_off)
        self.assertEqual(adapter.read_layout().reason, "not-supported")
        self.assertRefused("unsupported", lambda: fixture_call(adapter, 'set_power', False))
        self.assertFalse(any(r[1] == "POST" for r in fake.requests))

    def test_stop_waits_for_cancelled_frame_permit_within_original_budget(self):
        self.ready()
        frame = self.frame()
        fixture_call(self.adapter, 'apply_colours', frame)
        entered, release, stopped, cancelled = (threading.Event() for _ in range(4))
        results = []
        def wait(seconds):
            entered.set()
            self.assertTrue(release.wait(5))
            self.fake.clock.advance(seconds)
        self.adapter.transport._wait = wait
        def write():
            try: fixture_call(self.adapter, 'apply_colours', frame)
            except AdapterError as error: results.append(error.word)
        def stop():
            try:
                fixture_call(self.adapter, 'set_power', False)
                stopped.set()
            except AdapterError as error:
                results.append("stop:" + error.word)
        cancel = self.adapter.cancel
        def cancellation():
            cancel()
            cancelled.set()
        self.adapter.cancel = cancellation
        writer = threading.Thread(target=write)
        stopper = threading.Thread(target=stop)
        writer.start()
        try:
            self.assertTrue(entered.wait(5))
            received = self.fake.clock().mono
            stopper.start()
            self.assertTrue(cancelled.wait(5))
            self.assertIsNone(self.adapter.read_frame()["frame"])
        finally:
            release.set()
            writer.join(5)
            stopper.join(5)
        self.assertFalse(writer.is_alive() or stopper.is_alive())
        self.assertTrue(stopped.is_set())
        self.assertFalse(self.fake.state["on"])
        self.assertEqual(results, ["deadline-exceeded"])
        self.assertLess(self.fake.clock().mono-received, 3)

    def test_latest_look_fences_obsolete_permit_waiter(self):
        self.ready()
        held, release = threading.Event(), threading.Event()
        first_cancel, second_cancel = threading.Event(), threading.Event()
        results, cancellations = [], []
        cancel = self.adapter.cancel
        def cancellation():
            cancel()
            cancellations.append(True)
            (first_cancel if len(cancellations) == 1 else second_cancel).set()
        self.adapter.cancel = cancellation
        def holder():
            with self.adapter.transport.operation():
                held.set()
                self.assertTrue(release.wait(5))
        def look(on):
            try:
                fixture_call(self.adapter, 'set_power', on)
                results.append((on, "sent"))
            except AdapterError as error:
                results.append((on, error.word))
        owner = threading.Thread(target=holder)
        older, latest = threading.Thread(target=look, args=(True,)), threading.Thread(target=look, args=(False,))
        owner.start()
        try:
            self.assertTrue(held.wait(5))
            older.start()
            self.assertTrue(first_cancel.wait(5))
            latest.start()
            self.assertTrue(second_cancel.wait(5))
        finally:
            release.set()
            for worker in (owner, older, latest):
                if worker.ident is not None: worker.join(5)
        self.assertFalse(any(worker.is_alive() for worker in (owner, older, latest)))
        self.assertCountEqual(results, [(True, "deadline-exceeded"), (False, "sent")])
        self.assertFalse(self.fake.state["on"])
        self.assertEqual(len(self.writes()), 1)

    def test_skipped_due_observation_retries_next_tick_without_renewal(self):
        observed = self.adapter.observe()
        self.fake.clock.advance(5)
        with self.adapter.transport.operation():
            fixture_call(self.adapter, 'refresh', "health", force=True)
        self.assertEqual(self.adapter.observe(), observed)
        fixture_call(self.adapter, 'refresh', "health")
        self.assertGreater(self.adapter.observe().direct_health, observed.direct_health)

    def test_set_power_original_deadline_and_response_reservation_prevent_send(self):
        self.ready()
        self.adapter.transport._next_http = self.fake.clock().mono + 3.01
        self.assertRefused("deadline-exceeded", lambda: fixture_call(self.adapter, 'set_power', False))
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.adapter.dispatch_status().outcome, "not-sent")

    def test_listed_only_stop_does_not_cancel_local_state(self):
        adapter = self.fake.adapter(listed_only=True)
        adapter._frame = {"sent": "sentinel"}
        before = adapter._generation
        self.assertRefused("listed-only", lambda: fixture_call(adapter, 'set_power', False))
        self.assertEqual(adapter._generation, before)
        self.assertEqual(adapter._frame, {"sent": "sentinel"})

    def test_600ms_latency_no_longer_makes_a_frame_ambiguous(self):
        self.ready()
        self.fake.hook = lambda *args: self.fake.clock.advance(.6)
        fixture_call(self.adapter, 'apply_colours', self.frame(brightness=50))
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(self.adapter.dispatch_status().outcome, "accepted")
        self.assertFalse(self.adapter.observe().ambiguous)

    def test_three_second_deadline_includes_validation_and_reply_completion(self):
        self.ready()
        received = self.fake.clock().mono
        publish = self.adapter._publish
        def expensive_validation(*args, **kwargs):
            self.fake.clock.advance(1)
            return publish(*args, **kwargs)
        def late_reply(method, path, body):
            if method == "POST":
                self.fake.clock.advance(2.01)
        self.fake.hook = late_reply
        with patch.object(self.adapter, "_publish", side_effect=expensive_validation):
            self.assertRefused("deadline-exceeded", lambda: fixture_call(self.adapter, 'apply_colours', self.frame()))
        self.assertGreaterEqual(self.fake.clock().mono-received, 3)
        self.assertEqual(self.adapter.dispatch_status().outcome, "accepted")
        self.assertTrue(self.adapter.dispatch_status().cancelled)
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertEqual(self.adapter._owned_freezes, {0})
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_unknown_1d_firmware_cannot_use_0153_wire_codec(self):
        self.fake.info["ver"] = "0.16.0"
        fixture_call(self.adapter, 'refresh', "health", force=True)
        fixture_call(self.adapter, 'refresh', "layout")
        self.assertEqual(self.adapter.read_layout().reason, "not-supported")
        self.assertFalse(self.adapter.capabilities().spatial)
        self.assertFalse(self.adapter.capabilities().on_off)
        self.assertRefused("unsupported", lambda: fixture_call(self.adapter, 'set_power', False))
        self.assertEqual(self.writes(), [])

    def test_1150_point_ceiling_independent_of_device_buffer(self):
        # Planner isolation is necessary: 1150 wire pairs cannot fit even
        # ESP32's document. A buffer refusal must not mask this ceiling.
        geometry = self.ready().geometry
        seg = dict(geometry["segments"][0], stop=1150)
        path, _ = _contract_samples([seg], None)
        self.assertEqual(len(path["points"]), 1150)
        with self.assertRaises(Exception) as caught:
            _contract_samples([dict(seg, stop=1151)], None)
        self.assertEqual(caught.exception.reason, "size-limit")

    def test_per_chip_document_memory_is_conservative_against_independent_fake(self):
        for chip, capacity in (("esp32", 32767), ("ESP32-S2", 24576), ("esp8266", 10240)):
            accepted = rejected = False
            for count in (1, 200, 300, 500, 700, 900, 1000, 1150):
                fake = WledFake(count=count, chip=chip)
                adapter = fake.adapter()
                fixture_call(adapter, 'refresh', "layout")
                self.assertEqual(document_capacity(fake.info), capacity)
                if adapter.read_layout().status == "ready":
                    accepted = True
                    payload = adapter._pixel_body({p: "FF00FF" for p in adapter._plan})
                    self.assertGreaterEqual(16+document_memory(payload), fake.document_usage(payload))
                    self.assertLessEqual(fake.document_usage(payload), capacity)
                    layout = adapter.read_layout()
                    frame = ColourFrame(0, PlaySettings(), tuple(Sample(p["id"], dict(hue=300, sat=100))
                        for p in layout.path["points"]), layout.revision)
                    fixture_call(adapter, 'apply_colours', frame)
                    self.assertEqual(len(fake.pixels), count)
                else:
                    rejected = True
                    self.assertEqual(adapter.read_layout().reason, "size-limit")
                    self.assertFalse(any(r[1] == "POST" for r in fake.requests))
            self.assertTrue(accepted and rejected)
        fake = WledFake(count=2000, segments=[segment(stop=2000, grp=2)], chip="ESP32-S2")
        adapter = fake.adapter(max_write_bytes=24576)
        fixture_call(adapter, 'refresh', "layout")
        self.assertEqual(adapter.read_layout().reason, "size-limit")
        self.assertFalse(any(r[1] == "POST" for r in fake.requests))

    def test_matrix_box_excludes_gap_border_and_uses_same_centres_for_aspect(self):
        fake = WledFake(count=6, matrix=(5, 4), mapping=[-1]*5 + [-1, 0, 1, 2, -1]
            + [-1, 3, 4, 5, -1] + [-1]*5,
            segments=[segment(stop=5, stopY=4)])
        adapter = fake.adapter()
        geometry = adapter._geometry(fake.info, fake.state, fake.mapping)
        path, _ = _contract_samples(geometry["segments"], geometry["matrix"])
        self.assertEqual(path["aspect"], 2)
        points = {p["id"]: p for p in path["points"]}
        self.assertEqual([(points[f"seg:0:{i}"]["x"], points[f"seg:0:{i}"]["y"])
                          for i in range(6)], [(0, 0), (.5, 0), (1, 0), (0, 1), (.5, 1), (1, 1)])
        for point in points.values():
            angle = math.atan2((point["x"]-.5)*2, -(point["y"]-.5))/(2*math.pi) % 1
            self.assertEqual(point["position"], round(angle, 4) % 1)

    def test_reserved_effect_slots_cannot_be_selected(self):
        self.fake.effects = ["Solid", "RSVD", "Reference", "RSVD"]
        fixture_call(self.adapter, 'refresh', "effect-list")
        self.assertEqual([r.id for r in self.adapter.read_effects().items], ["wled:0", "wled:2"])
        self.assertRefused("bad-request", lambda: fixture_call(self.adapter, 'play_effect', "wled:1", PlaySettings()))
        self.assertEqual(self.writes(), [])

    def test_malformed_second_2d_snapshot_has_no_raw_exception(self):
        fake, evidence = matrix_fixture()
        self.fake, self.adapter = fake, fake.adapter(evidence=evidence)
        calls = []
        def hook(method, path, body):
            if path == "/json/si":
                calls.append(path)
                if len(calls) == 2:
                    fake.state = ["malformed"]
        fake.hook = hook
        fixture_call(self.adapter, 'refresh', "layout")
        self.assertEqual(self.adapter.read_layout().status, "unavailable")
        self.assertEqual(self.writes(), [])

    def test_4096_map_entries_ceiling_not_masked_by_point_count(self):
        fake = WledFake(count=1, matrix=(4096, 1), mapping=[0]+[-1]*4095,
                        segments=[segment(stop=4096, stopY=1)])
        adapter = fake.adapter()
        # Check the resource ceiling before geometry membership or pixel fit.
        with self.assertRaises(Exception) as caught:
            adapter._geometry(fake.info, fake.state, dict(map=[0]+[-1]*4096))
        self.assertEqual(caught.exception.reason, "size-limit")



def as_public(value):
    from dataclasses import asdict
    return asdict(value)


class SafetyAndBudgetTests(FakeOracle, ErrorAssertions, unittest.TestCase):
    def test_recursive_allowlist_forbids_all_persistent_and_unrelated_keys(self):
        forbidden = ("win", "np", "lx", "sel", "psave", "pdel", "ps", "pd", "playlist", "pl", "ledmap", "lor", "live", "rb",
                     "wifi", "ota", "security", "cfg", "mainseg", "udpn", "nl", "time", "v", "transition",
                     "start", "stop", "startY", "stopY", "grp", "spc", "of", "rev", "mi", "rY", "mY", "tp",
                     "m12", "n", "rpt", "set", "sx", "ix", "pal", "fxdef")
        for key in forbidden:
            for nested in (False, True):
                body = dict(on=True, seg=[dict(id=0, on=True)])
                (body["seg"][0] if nested else body)[key] = 1
                self.assertRefused("bad-request", lambda: validate_state(body, (0,)))
        for payload in ([0, {"psave": 1}], [0, [255, 0, {"pdel": 1}]], [0, "FF0000", 0, "00FF00"]):
            self.assertRefused("bad-request", lambda: validate_state(dict(seg=[dict(id=0, i=payload)]), (0,)))
        self.assertRefused("bad-request", lambda: validate_state(dict(seg=[dict(id=0, frz=False)]), (0,)))

    def test_exact_key_sets_and_generated_unknown_keys_are_rejected(self):
        self.assertEqual(ROOT_STATE_KEYS, {"on", "bri", "tt", "seg"})
        self.assertEqual(SEGMENT_STATE_KEYS, {"id", "on", "bri", "fx", "col", "frz", "i"})
        # Every short lowercase key (including win, np, lx, sel), all known
        # longer WLED controls, and synthetic future keys. Closed sets above
        # pin the infinite remainder; this exercises the actual validator.
        keys = set("".join(parts) for n in (1, 2, 3) for parts in itertools.product("abcdefghijklmnopqrstuvwxyz", repeat=n))
        keys.update(("psave", "pdel", "playlist", "ledmap", "mainseg", "startY", "stopY", "fxdef", "future-control"))
        for nested, allowed in ((False, ROOT_STATE_KEYS), (True, SEGMENT_STATE_KEYS)):
            for key in keys-allowed:
                body = dict(on=True, seg=[dict(id=0, on=True)])
                (body["seg"][0] if nested else body)[key] = "PS=1&RB"
                self.assertRefused("bad-request", lambda: validate_state(body, (0,)))

    def test_transition_hex_and_complete_membership_bounds(self):
        for transition in (-1, 36001, True, 1.5):
            self.assertRefused("bad-request", lambda: validate_state(dict(tt=transition, seg=[dict(id=0, on=True)]), (0,)))
        for transition in (0, 36000):
            validate_state(dict(tt=transition, seg=[dict(id=0, on=True)]), (0,))
        for colour in ("ff0000", "GG0000", "FF000", "FF00000", "FF0000\n", 1, {"win": "PS=1"}):
            self.assertRefused("bad-request", lambda: validate_state(dict(seg=[dict(id=0, i=[0, colour])]), (0,)))
        self.assertRefused("bad-request", lambda: validate_state(dict(seg=[dict(id=0, on=True)]), (0, 1)))
        self.assertRefused("bad-request", lambda: validate_state(dict(seg=[dict(id=0, on=True), dict(id=0, on=True)]), (0,)))

    def test_handoff_copy_cannot_be_mutated_by_before_send_callback(self):
        fake = WledFake()
        transport = fake.transport()
        body = dict(on=True, seg=[dict(id=0, on=True)])
        def mutation():
            body["win"] = "PS=1&RB"
        with transport.operation():
            transport.call("POST", "/json/state", body, deadline=3, is_current=lambda: True,
                           segment_ids=(0,), before_send=mutation, capacity=32767)
        self.assertNotIn("win", fake.requests[0][3])
        self.assertIn("win", body)

    def test_fake_oracle_records_rejections_even_when_transport_sanitizes_them(self):
        fake = WledFake()
        transport = fake.transport()
        with patch("service.adapters.wled.validate_state", return_value=None):
            with transport.operation():
                self.assertRefused("ambiguous-command", lambda: transport.call("POST", "/json/state",
                    dict(win="PS=1", seg=[dict(id=0, on=True)]), deadline=3,
                    is_current=lambda: True, segment_ids=(0,), capacity=32767))
        self.assertEqual(fake.violations, ["fake rejects state keys"])
        # This test deliberately provokes and checks the oracle. Every ordinary
        # acceptance/error-path test leaves violations empty for tearDown.
        fake.violations.clear()

    def test_transport_paths_are_allowlisted_before_any_binding_call(self):
        fake = WledFake()
        transport = fake.transport()
        for method, path, body in (("POST", "/json/cfg", {}), ("POST", "/json", {}), ("GET", "/json/cfg", None),
                                   ("GET", "/json", None), ("GET", "/presets.json", None),
                                   ("POST", "/json/state", {"psave": 1})):
            word = "bad-request" if path == "/json/state" else "unsupported"
            self.assertRefused(word, lambda: transport.call(method, path, body, deadline=3, is_current=lambda: True, segment_ids=(0,)))
        self.assertEqual(fake.requests, [])

    def test_http_body_ceiling_is_independent_of_document_capacity(self):
        fake = WledFake()
        transport = fake.transport(max_write_bytes=131072)
        body = dict(seg=[dict(id=0, i=[v for index in range(60000, 61100) for v in (index, "FFFFFF")])])
        self.assertGreaterEqual(len(json.dumps(body, separators=(",", ":")).encode()), 16384)
        with transport.operation():
            self.assertRefused("size-limit", lambda: transport.call("POST", "/json/state", body,
                deadline=3, is_current=lambda: True, segment_ids=(0,), capacity=131072))
        self.assertEqual(transport.max_write_bytes, 16383)
        self.assertEqual(fake.requests, [])

    def test_rate_budget_includes_reads_preparation_and_frames_without_bursts(self):
        fake = grouped_strip()
        adapter = fake.adapter()
        for surface in ("health", "layout", "effect-list", "current"):
            fixture_call(adapter, 'refresh', surface)
        layout = adapter.read_layout()
        frame = ColourFrame(0, PlaySettings(), tuple(Sample(p["id"], dict(ct=370)) for p in layout.path["points"]), layout.revision)
        fixture_call(adapter, 'apply_colours', frame)
        fixture_call(adapter, 'apply_colours', frame)
        fixture_call(adapter, 'set_power', False)
        times = [r[0] for r in fake.requests]
        self.assertTrue(all(b-a >= .5 for a, b in zip(times, times[1:])))
        bulk = [r[0] for r in fake.requests if r[1] == "POST" and any("i" in s for s in r[3]["seg"])]
        self.assertTrue(all(b-a >= 1 for a, b in zip(bulk, bulk[1:])))

    def test_shared_transport_rejects_concurrent_and_reentrant_operations(self):
        fake = WledFake()
        transport = fake.transport()
        adapter = WledAdapter(AdapterConfig("strip", "wled"), transport=transport)
        fixture_call(adapter, 'refresh', "health")
        before = list(fake.requests)
        with transport.operation():
            self.assertRefused("deadline-exceeded", lambda: fixture_call(adapter, 'set_power', False))
            self.assertRefused("deadline-exceeded", lambda: enter_operation(transport))
        self.assertEqual(fake.requests, before)

    def test_shared_controller_lane_has_one_request_in_flight_across_threads(self):
        entered, release = threading.Event(), threading.Event()
        errors = []
        fake = WledFake()
        transport = fake.transport()
        def hook(method, path, body):
            entered.set()
            if not release.wait(5): raise AssertionError("test barrier deadline")
        fake.hook = hook
        def request():
            try:
                with transport.operation():
                    transport.call("GET", "/json/info", deadline=3, is_current=lambda: True)
            except BaseException as error:
                errors.append(error)
        worker = threading.Thread(target=request)
        worker.start()
        try:
            self.assertTrue(entered.wait(5))
            self.assertRefused("deadline-exceeded", lambda: enter_operation(transport))
            self.assertEqual(len(fake.requests), 1)
        finally:
            release.set()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])

    def test_deadline_before_dispatch_does_not_start_request(self):
        fake = WledFake()
        transport = fake.transport()
        with transport.operation():
            self.assertRefused("deadline-exceeded", lambda: transport.call("GET", "/json/info", deadline=0, is_current=lambda: True))
        self.assertEqual(fake.requests, [])

    def test_retry_after_and_finite_backoff_are_shared_no_immediate_replay(self):
        fake = WledFake()
        transport = fake.transport()
        fake.fault = "throttle"
        with transport.operation():
            self.assertRefused("device-unreachable", lambda: transport.call("GET", "/json/info", deadline=3, is_current=lambda: True))
            self.assertRefused("deadline-exceeded", lambda: transport.call("GET", "/json/info", deadline=3, is_current=lambda: True))
        self.assertEqual(len(fake.requests), 1)
        fake.clock.advance(2)
        fake.fault = None
        with transport.operation(): transport.call("GET", "/json/info", deadline=5, is_current=lambda: True)
        self.assertEqual(len(fake.requests), 2)
        for retry_after in (math.inf, math.nan, -1, 61, True, None):
            clock = ManualClock()
            def throttle(*args, **kwargs): raise WledThrottle(retry_after)
            transport = WledTransport(throttle, clock=clock, wait=clock.advance)
            delays = []
            for _ in range(7):
                with transport.operation():
                    self.assertRefused("device-unreachable", lambda: transport.call("GET", "/json/info", deadline=clock().mono+3, is_current=lambda: True))
                delays.append(transport._retry_at-clock().mono)
                clock.advance(delays[-1])
            self.assertEqual(delays, [1, 2, 4, 8, 16, 30, 30])

    def test_raw_limit_duplicate_json_and_nonfinite_never_reach_projections(self):
        for payload in (b'{"live":true,"live":false}', b'{"live":NaN}', b'x'*1048577, b'"\\ud800"'):
            clock = ManualClock()
            transport = WledTransport(lambda *a, **k: payload, clock=clock, wait=clock.advance)
            with transport.operation():
                self.assertRefused("device-unreachable", lambda: transport.call("GET", "/json/info", deadline=3, is_current=lambda: True))


def enter_operation(transport):
    with transport.operation(): pass


class WledConformance(FakeOracle, AdapterConformance, unittest.TestCase):
    @staticmethod
    def make_adapter(clock, listed_only):
        fake = WledFake(clock=clock)
        adapter = fake.adapter(listed_only=listed_only)
        adapter.events, adapter.wire_fake = fake.events, fake
        return adapter

    def test_dispatch_classes_and_complete_batch_publication(self):
        # WLED has one power component. Its real two-component batch is a
        # power-up preparation followed by pixels; exercise that wire path.
        fake = self.adapter.wire_fake
        self.assertEqual(dispatch_call(self.adapter, "set_power", False).outcome, "accepted")
        for fault, outcome in (("connect-before-send", "not-sent"), ("reject-json", "definitely-rejected")):
            fake.fault = None
            dispatch_call(self.adapter, "refresh", "health", force=True)
            fake.fault = fault
            result = dispatch_call(self.adapter, "set_power", False)
            self.assertEqual((result.outcome, result.error, result.components),
                             (outcome, "device-unreachable", (outcome,)))
            self.assertIsNone(self.adapter.snapshot().quarantine)
            self.assertIsNone(result.frame)
        fake.fault = None
        dispatch_call(self.adapter, "refresh", "layout")
        layout = self.adapter.read_layout()
        frame = ColourFrame(0, PlaySettings(), tuple(Sample(p["id"], dict(ct=370))
                           for p in layout.path["points"]), layout.revision)
        for fault, outcome in (("reject-json", "known-partial"), ("timeout-after-write", "uncertain")):
            fake.fault = None
            fake.state["on"] = False
            fake.hook = None
            dispatch_call(self.adapter, "refresh", "health", force=True)
            self.adapter.cancel()
            def second_component(method, path, body):
                if method == "POST" and any("i" in s for s in body["seg"]):
                    fake.fault = fault
            fake.hook = second_component
            result = dispatch_call(self.adapter, "apply_colours", frame)
            component = "definitely-rejected" if outcome == "known-partial" else "uncertain"
            self.assertEqual((result.outcome, result.components, result.cancelled),
                             (outcome, ("accepted", component), True))
            self.assertIsNone(result.frame)
            self.assertIsNone(self.adapter.read_frame()["frame"])
            if outcome == "uncertain":
                snapshot = self.adapter.snapshot()
                self.assertEqual((result.error, result.quarantine_epoch),
                                 ("ambiguous-command", snapshot.quarantine.epoch))
                self.assertEqual(snapshot.quarantine.route, "direct")
                self.assertTrue(snapshot.quarantine.outputs and snapshot.quarantine.dispatches)
            else:
                self.assertEqual(result.error, "device-unreachable")
                self.assertIsNone(self.adapter.snapshot().quarantine)

    def test_stop_and_acknowledgement_never_clear_quarantine(self):
        fake = self.adapter.wire_fake
        fake.fault = "timeout-after-write"
        result = dispatch_call(self.adapter, "set_power", False)
        self.assertEqual(result.outcome, "uncertain")
        epoch = result.quarantine_epoch
        before = list(fake.events)
        result = dispatch_call(self.adapter, "set_power", False, stop=True)
        self.assertEqual((result.outcome, result.error, result.cancelled, result.quarantine_epoch),
                         ("not-sent", "ambiguous-command", True, epoch))
        self.assertEqual(fake.events, before)
        self.assertEqual(dispatch_call(self.adapter, "pairing_start").outcome, "accepted")
        fake.fault = None
        for surface in ("health", "layout", "effect-list", "current"):
            self.assertEqual(dispatch_call(self.adapter, "refresh", surface, force=True).outcome, "accepted")
            self.assertEqual(self.adapter.snapshot().quarantine.epoch, epoch)
        self.assertEqual(self.adapter.configure_connection(mode="direct", fallback=False).outcome, "accepted")
        self.assertTrue(self.adapter.observe().ambiguous)
        quarantine = self.adapter.snapshot().quarantine
        result = dispatch_call(self.adapter, "reconcile", epoch=epoch)
        self.assertEqual((result.outcome, result.error, result.quarantine_epoch), ("accepted", None, None))
        snapshot = self.adapter.snapshot()
        self.assertIsNone(snapshot.quarantine)
        self.assertTrue(snapshot.reconciliation.qualifies(quarantine))
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_effect_list_and_current_have_independent_windows(self):
        # The reusable memory case assumes zero-duration requests. This real
        # budget fixture advances virtual time while waiting for HTTP slots;
        # measure each exact boundary from its successful observation instead.
        fixture_call(self.adapter, 'refresh', "effect-list")
        fixture_call(self.adapter, 'refresh', "current")
        effects = self.adapter.read_effects()
        self.assertEqual(effects.status, "ready")
        self.assertIsNone(effects.current[0].effect)
        self.assertRefused("bad-request", lambda: fixture_call(self.adapter, 'play_effect', "unknown", PlaySettings()))
        current = self.adapter._effects.observed
        self.assertEqual(self.adapter.read_effects(at=replace(current, mono=current.mono+30)).status, "ready")
        self.assertEqual(self.adapter.read_effects(at=replace(current, mono=current.mono+30.0001)).status, "stale")
        self.clock.advance(30.0001)
        fixture_call(self.adapter, 'refresh', "health")
        result = fixture_call(self.adapter, 'play_effect', effects.items[0].id, PlaySettings())
        self.assertEqual(result["samples"], [])
        self.assertIsNone(result["sent"]["program"])
        listed = self.adapter._effects.listed
        self.assertTrue(self.adapter._effects.list_valid(replace(listed, mono=listed.mono+900)))
        self.assertFalse(self.adapter._effects.list_valid(replace(listed, mono=listed.mono+900.0001)))
        self.clock.advance(listed.mono+900.0001-self.clock().mono)
        fixture_call(self.adapter, 'refresh', "health")
        fixture_call(self.adapter, 'refresh', "current")
        self.assertEqual(self.adapter._effects.listed, listed)
        self.assertRefused("cache-stale", lambda: fixture_call(self.adapter, 'play_effect', effects.items[0].id, PlaySettings()))


if __name__ == "__main__":
    unittest.main()
