"""WLED adapter, exact fake wire expansion, safety and budget acceptance."""

from copy import deepcopy
from dataclasses import replace
import json
import math
import socket
import threading
import unittest
from unittest.mock import patch

from service.adapters.base import (
    Adapter, AdapterConfig, ColourFrame, PlaySettings, Sample, revision,
)
from service.adapters.memory import ManualClock
from service.adapters.wled import (
    WledAdapter, WledThrottle, WledTransport, WireEvidence, colour_rgb, validate_state,
)
from fakes.wled_fake import WledFake, grouped_strip, matrix_fixture, segment
from test_adapter_interface import AdapterConformance, ErrorAssertions


class WledTests(ErrorAssertions, unittest.TestCase):
    def setUp(self):
        self.fake = WledFake()
        self.adapter = self.fake.adapter()
        self.adapter.refresh("health")

    def ready(self, fake=None, evidence=None):
        if fake is not None:
            self.fake, self.adapter = fake, fake.adapter(evidence=evidence)
            self.adapter.refresh("health")
        self.adapter.refresh("layout")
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
            self.assertEqual(adapter.pairing_start().body(), dict(contract_version=3, paired=True))
            self.assertFalse(adapter.truth().reachable)
            self.assertEqual(fake.requests, [])

    def test_passive_projections_are_detached_and_do_not_poll(self):
        self.ready()
        self.adapter.refresh("effect-list")
        self.adapter.refresh("current")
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
        result = self.adapter.apply_colours(frame)
        self.assertEqual({a for a, c in self.fake.pixels.items() if c == (255, 0, 0)}, {0, 1, 9, 10})
        self.assertEqual({a for a, c in self.fake.pixels.items() if c == (0, 255, 0)}, {3, 4, 6, 7})
        self.assertTrue({2, 5, 8}.isdisjoint(self.fake.pixels))
        self.assertEqual(len(result["samples"]), 2)
        self.assertEqual(self.writes()[-1][3]["seg"][0]["i"], [0, "FF0000", 1, "00FF00"])

    def test_offset_reverse_is_applied_once_and_wire_index_is_not_physical(self):
        fake = WledFake(count=8, segments=[segment(start=2, stop=8, rev=True, of=2)])
        self.ready(fake)
        frame = self.frame([dict(hue=0, sat=100)] + [dict(hue=120, sat=100)]*5)
        self.adapter.apply_colours(frame)
        # Contract a=2 -> t=2 -> destination=2+(5-2)=5.
        self.assertEqual({a for a, c in fake.pixels.items() if c == (255, 0, 0)}, {5})
        self.assertEqual(set(fake.pixels), set(range(2, 8)))
        self.assertNotEqual(self.adapter._plan["seg:0:0"], (5,))

    def test_partial_group_and_single_sample(self):
        fake = WledFake(count=5, segments=[segment(stop=5, grp=3, spc=1)])
        self.ready(fake)
        self.adapter.apply_colours(self.frame([dict(hue=0, sat=100), dict(hue=120, sat=100)]))
        self.assertEqual(set(fake.pixels), {0, 1, 2, 4})
        fake = WledFake(count=3, segments=[segment(stop=3, grp=3)])
        layout = self.ready(fake)
        self.assertEqual(layout.path["points"], [dict(id="seg:0:0", x=.5, y=.5, position=0, placed="device")])

    def test_multiple_segments_sort_path_and_current_numerically(self):
        fake = WledFake(count=8, segments=[segment(12, 4, 8, fx=3), segment(2, 0, 4, fx=1)])
        layout = self.ready(fake)
        self.assertEqual([p["id"] for p in layout.path["points"][:4]], ["seg:2:0", "seg:12:0", "seg:2:1", "seg:12:1"])
        self.adapter.refresh("effect-list")
        self.adapter.refresh("current")
        effects = self.adapter.read_effects()
        self.assertEqual([(c.scope, c.effect.id) for c in effects.current], [("segment:2", "wled:1"), ("segment:12", "wled:3")])

    def test_matrix_serpentine_gaps_reversed_segments_and_grouped_mirror(self):
        fake, evidence = matrix_fixture()
        layout = self.ready(fake, evidence)
        self.assertEqual(layout.path["rule"], "clockwise-v1")
        self.assertEqual(layout.path["aspect"], 1.3333)
        self.assertEqual(layout.geometry["matrix"]["map"], [0, 1, -1, 2, 6, 5, 4, 3, 7, -1, 8, 9])
        self.assertEqual(len(layout.path["points"]), 6)
        self.adapter.apply_colours(self.frame([dict(hue=120, sat=100)]*6))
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
            adapter.refresh("health")
            adapter.refresh("layout")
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
        self.adapter.apply_colours(self.frame([dict(ct=370)]*6))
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
        self.adapter.apply_colours(ColourFrame(0, PlaySettings(), samples, layout.revision))
        self.assertEqual({a for a, c in fake.pixels.items() if c == (255, 0, 0)}, {2})
        self.assertEqual(set(fake.pixels), set(range(6)))

    def test_nonrepresentable_native_group_mirror_never_guesses(self):
        fake = WledFake(count=12, segments=[segment(stop=12, grp=2, spc=1, mi=True)])
        adapter = fake.adapter()
        adapter.refresh("layout")
        self.assertEqual(adapter.read_layout().reason, "not-supported")

    def test_1d_active_default_map_is_read_and_never_assumed_identity(self):
        for mapping, reason in (([0, 1, 2, 3], None), ([3, 2, 1, 0], "not-supported")):
            fake = WledFake(mapping=mapping)
            adapter = fake.adapter()
            adapter.refresh("layout")
            self.assertEqual(adapter.read_layout().reason, reason)
            self.assertTrue(any(r[2] == "/ledmap.json" for r in fake.requests))
            self.assertEqual(adapter.capabilities().spatial, reason is None)

    def test_new_default_map_after_layout_refuses_before_output(self):
        self.ready()
        frame = self.frame()
        self.fake.mapping = dict(map=[3, 2, 1, 0])
        self.assertRefused("cache-stale", lambda: self.adapter.apply_colours(frame))
        self.assertEqual(self.writes(), [])

    def test_2d_unknown_mirror_y_or_missing_active_map_refuses_spatial(self):
        for mode in ("mirror-y", "missing-map"):
            fake, evidence = matrix_fixture()
            if mode == "mirror-y": fake.state["seg"][0]["mY"] = True
            else: fake.mapping = None
            adapter = fake.adapter(evidence=evidence)
            adapter.refresh("layout")
            self.assertEqual(adapter.read_layout().reason, "not-supported")
            self.assertFalse(adapter.capabilities().spatial)

    def test_layout_and_effect_list_expire_while_waiting_for_write_slot(self):
        self.ready()
        frame = self.frame()
        self.fake.clock.advance(self.adapter._layout.observed.mono+899-self.fake.clock().mono)
        self.adapter.refresh("health")
        self.assertRefused("cache-stale", lambda: self.adapter.apply_colours(frame))
        self.assertEqual(self.writes(), [])
        # A fresh effect list is independent, but it too must remain fresh at
        # the final socket handoff after authoritative reads and budget wait.
        self.adapter.refresh("effect-list")
        self.fake.clock.advance(self.adapter._effects.listed.mono+899-self.fake.clock().mono)
        self.adapter.refresh("health")
        self.assertRefused("cache-stale", lambda: self.adapter.play_effect("wled:1", PlaySettings()))
        self.assertEqual(self.writes(), [])

    def test_runtime_state_does_not_fabricate_readback_after_effect_select(self):
        self.adapter.refresh("effect-list")
        self.adapter.refresh("current")
        old = self.adapter.read_effects()
        self.adapter.play_effect("wled:1", PlaySettings())
        self.assertEqual(self.adapter.read_effects(), old)
        self.adapter.refresh("current")
        self.assertEqual(self.adapter.read_effects().current[0].effect.id, "wled:1")

    def test_unreachable_refresh_never_auto_resumes_previous_frame(self):
        self.ready()
        self.adapter.apply_colours(self.frame())
        before = len(self.writes())
        self.fake.offline = True
        self.adapter.refresh("health")
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.fake.offline = False
        self.adapter.refresh("health")
        self.assertEqual(len(self.writes()), before)
        self.assertIsNone(self.adapter.read_frame()["frame"])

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
            adapter.refresh("layout")
            self.assertEqual(adapter.read_layout().reason, "invalid-layout", change)
            self.assertFalse(adapter.capabilities().spatial)

    def test_invalid_segments_refuse_without_repair(self):
        for field, value in (("grp", 0), ("grp", True), ("spc", -1), ("rev", 1),
                             ("start", 4), ("stop", 5), ("stopY", 2)):
            fake = WledFake()
            fake.state["seg"][0][field] = value
            adapter = fake.adapter()
            adapter.refresh("layout")
            self.assertEqual(adapter.read_layout().reason, "invalid-layout", field)
        for field in ("grp", "spc", "of", "rev", "mi"):
            fake = WledFake()
            fake.state["seg"][0].pop(field)
            adapter = fake.adapter()
            adapter.refresh("layout")
            self.assertEqual(adapter.read_layout().reason, "invalid-layout", field)

    def test_layout_count_limit_does_not_disable_native_effects(self):
        fake = WledFake(count=1151)
        self.fake, self.adapter = fake, fake.adapter()
        self.adapter.refresh("health")
        self.adapter.refresh("layout")
        self.assertEqual(self.adapter.read_layout().reason, "size-limit")
        self.assertFalse(self.adapter.capabilities().spatial)
        self.assertRefused("layout-size-limit", lambda: self.adapter.apply_colours(ColourFrame(0, PlaySettings(), (Sample("seg:0:0", dict(ct=370)),))))
        self.adapter.refresh("effect-list")
        self.adapter.play_effect("wled:1", PlaySettings())
        self.assertTrue(self.writes())

    def test_grouping_can_make_large_physical_strip_fit(self):
        fake = WledFake(count=2000, segments=[segment(stop=2000, grp=2)])
        self.fake, self.adapter = fake, fake.adapter(max_write_bytes=24576)
        self.adapter.refresh("health")
        layout = self.ready()
        self.assertEqual(len(layout.path["points"]), 1000)
        self.assertEqual(layout.geometry["led_count"], 2000)

    def test_small_device_json_buffer_refuses_complete_layout(self):
        fake = WledFake(count=100)
        adapter = fake.adapter(max_write_bytes=256)
        adapter.refresh("layout")
        self.assertEqual(adapter.read_layout().reason, "size-limit")
        self.assertFalse(adapter.capabilities().spatial)
        self.assertFalse(any(r[1] == "POST" for r in fake.requests))

    def test_effect_catalogue_ids_duplicate_labels_and_current_none(self):
        self.adapter.refresh("effect-list")
        self.adapter.refresh("current")
        effects = self.adapter.read_effects()
        self.assertEqual([i.id for i in effects.items], ["wled:0", "wled:1", "wled:2", "wled:3"])
        self.assertEqual(effects.items[1].name, effects.items[2].name)
        self.assertEqual([(c.scope, c.effect) for c in effects.current], [("segment:0", None)])
        first = effects.revision
        self.fake.clock.advance(5)
        self.adapter.refresh("current")
        self.assertEqual(self.adapter.read_effects().revision, first)

    def test_unknown_current_does_not_block_fresh_native_selection(self):
        self.adapter.refresh("effect-list")
        self.fake.state["seg"][0]["fx"] = 500
        self.fake.clock.advance(5)
        self.adapter.refresh("current")
        self.assertEqual(self.adapter.read_effects().reason, "unknown-current")
        self.assertEqual(self.adapter.read_effects().current, ())
        result = self.adapter.play_effect("wled:2", PlaySettings())
        self.assertEqual(result["sent"]["effect"], dict(id="wled:2", name="Reference"))
        self.assertEqual(self.writes()[-1][3]["seg"][0]["fx"], 2)

    def test_effect_list_expiry_is_independent_of_current(self):
        self.adapter.refresh("effect-list")
        listed = self.adapter._effects.listed.mono
        self.fake.clock.advance(listed+900-self.fake.clock().mono)
        self.adapter.refresh("current")
        self.assertTrue(self.adapter._effects.list_valid(type(self.fake.clock())(0, listed+900)))
        self.assertFalse(self.adapter._effects.list_valid(type(self.fake.clock())(0, listed+900.0001)))
        self.assertEqual(self.adapter._effects.listed.mono, listed)
        self.assertRefused("cache-stale", lambda: self.adapter.play_effect("wled:1", PlaySettings()))

    def test_effect_name_or_catalogue_limits_refuse_whole_list(self):
        for effects in (["x"*97], ["\u202eUnsafe"], ["\ud800"], ["Reference"]*513):
            self.fake.clock.advance(5)
            self.fake.effects = effects
            self.adapter.refresh("effect-list")
            self.assertEqual((self.adapter.read_effects().status, self.adapter.read_effects().reason), ("unavailable", "size-limit"))
            self.assertFalse(self.adapter.capabilities().effects)

    def test_escaped_effect_envelope_limit(self):
        fake = WledFake(count=256, segments=[segment(i, i, i+1, fx=1) for i in range(256)])
        fake.effects = ["\""*96]*512
        adapter = fake.adapter()
        adapter.refresh("health")
        adapter.refresh("effect-list")
        self.assertNotEqual(adapter.read_effects().reason, "size-limit")  # list alone fits
        adapter.refresh("current")
        self.assertEqual(adapter.read_effects().reason, "size-limit")  # complete answer does not
        self.assertFalse(adapter.capabilities().effects)

    def test_effect_lookup_rejects_names_unknown_ids_and_objects(self):
        self.adapter.refresh("effect-list")
        for value in ("Reference", "wled:01", "wled:4", {"id": "wled:1", "name": "Reference"}):
            self.assertRefused("bad-request", lambda: self.adapter.play_effect(value, PlaySettings()))
        self.assertEqual(self.writes(), [])

    def test_only_owned_freezes_released_before_native_effect(self):
        self.ready()
        self.adapter.apply_colours(self.frame())
        self.adapter.refresh("effect-list")
        self.adapter.play_effect("wled:1", PlaySettings())
        self.assertIs(self.writes()[-1][3]["seg"][0]["frz"], False)
        self.assertFalse(self.fake.state["seg"][0]["frz"])
        self.adapter.play_effect("wled:2", PlaySettings())
        self.assertNotIn("frz", self.writes()[-1][3]["seg"][0])

    def test_external_live_freeze_playlist_block_every_safe_look(self):
        for source in ("live", "freeze", "playlist"):
            fake = WledFake()
            adapter = fake.adapter()
            adapter.refresh("health")
            if source == "live": fake.info["live"] = True
            if source == "freeze": fake.state["seg"][0]["frz"] = True
            if source == "playlist": fake.state["pl"] = 2
            # Authoritative recheck catches ownership changes after health.
            self.assertRefused("syncing", lambda: adapter.set_power(False))
            self.assertFalse(any(r[1] == "POST" for r in fake.requests))

    def test_external_ordinary_change_cancels_complete_frame_without_repaint(self):
        self.ready()
        self.adapter.apply_colours(self.frame())
        before = len(self.writes())
        self.fake.state["bri"] = 40
        self.adapter.refresh("health")
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertEqual(len(self.writes()), before)
        self.assertEqual(self.adapter.truth().state, "syncing")  # unknown frozen owner

    def test_listed_only_second_controller_never_driven(self):
        first, second = WledFake(light="strip-a"), WledFake(light="strip-b")
        a, b = first.adapter(), second.adapter(listed_only=True)
        for adapter in (a, b):
            for surface in ("health", "layout", "effect-list", "current"): adapter.refresh(surface)
        a.set_power(False)
        before = deepcopy(second.requests)
        for action in (b.pairing_start, lambda: b.set_power(False), lambda: b.set_power(True),
                       lambda: b.play_effect("invalid", PlaySettings()),
                       lambda: b.apply_colours(None)):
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
            self.assertRefused("bad-request", lambda: self.adapter.apply_colours(value))
        self.assertRefused("cache-stale", lambda: self.adapter.apply_colours(replace(frame, layout_revision="0"*64)))
        self.assertEqual(self.fake.requests, before)

    def test_frame_digest_copy_brightness_once_and_instantaneous_pixels(self):
        self.ready()
        result = self.adapter.apply_colours(self.frame(brightness=50))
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
        self.adapter.set_power(True, colour=dict(ct=370))
        body = self.writes()[-1][3]
        self.assertEqual(body["bri"], round(200*255/254))
        self.assertEqual(body["tt"], 20)
        self.assertEqual(body["seg"][0]["fx"], 0)
        self.adapter.set_power(False)
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_global_power_refuses_new_unreviewed_active_segments(self):
        self.fake.state["seg"].append(segment(1, 4, 6))
        self.assertRefused("unsupported", lambda: self.adapter.set_power(False))
        self.assertEqual(self.writes(), [])

    def test_udp_notification_enabled_or_unknown_never_drives_other_controllers(self):
        for value in (dict(send=True), dict(send=0), {}, None):
            self.fake.state["udpn"] = value
            self.assertRefused("unsupported", lambda: self.adapter.set_power(False))
            self.assertEqual(self.writes(), [])
            self.assertFalse(self.adapter.capabilities().on_off)
            self.fake.state["udpn"] = dict(send=False)
            self.fake.clock.advance(5)
            self.adapter.refresh("health")

    def test_unknown_freeze_or_playlist_guard_never_becomes_ready(self):
        for key in ("frz", "pl"):
            fake = WledFake()
            (fake.state["seg"][0] if key == "frz" else fake.state).pop(key)
            adapter = fake.adapter()
            adapter.refresh("health")
            self.assertEqual(adapter.truth().connection["blocked"], "sync-unknown")
            self.assertFalse(adapter.truth().reachable)
            self.assertRefused("sync-unknown", lambda: adapter.set_power(False))

    def test_layout_geometry_change_invalidates_pinned_frame_before_write(self):
        self.ready()
        frame = self.frame()
        self.fake.state["seg"][0]["rev"] = True
        self.assertRefused("cache-stale", lambda: self.adapter.apply_colours(frame))
        self.assertEqual(self.writes(), [])

    def test_map_change_without_identity_change_is_rechecked_before_frame(self):
        fake, evidence = matrix_fixture()
        self.ready(fake, evidence)
        frame = self.frame()
        fake.mapping["map"][0], fake.mapping["map"][1] = fake.mapping["map"][1], fake.mapping["map"][0]
        self.assertRefused("cache-stale", lambda: self.adapter.apply_colours(frame))
        self.assertEqual(self.writes(), [])

    def test_cancellation_before_handoff_and_after_response(self):
        self.ready()
        frame = self.frame()
        def before(method, path, body):
            if path == "/json/info": self.adapter.cancel()
        self.fake.hook = before
        self.assertRefused("stale", lambda: self.adapter.apply_colours(frame))
        self.assertEqual(self.writes(), [])
        self.fake.hook = None
        def after(method, path, body):
            if method == "POST": self.adapter.cancel()
        self.fake.hook = after
        self.assertRefused("ambiguous-command", lambda: self.adapter.apply_colours(frame))
        self.assertIsNone(self.adapter.read_frame()["frame"])
        count = len(self.writes())
        self.adapter.refresh("health")
        self.assertRefused("ambiguous-command", lambda: self.adapter.set_power(False))
        self.assertEqual(len(self.writes()), count)

    def test_cancellation_between_dispatch_and_publication_never_revives_frame(self):
        self.ready()
        dispatch = self.adapter._dispatch
        def finish_then_cancel(*args, **kwargs):
            dispatch(*args, **kwargs)
            self.adapter.cancel()
        with patch.object(self.adapter, "_dispatch", side_effect=finish_then_cancel):
            self.assertRefused("stale", lambda: self.adapter.apply_colours(self.frame()))
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_matrix_dimensions_change_refuses_cached_layout_before_write(self):
        fake, evidence = matrix_fixture()
        self.ready(fake, evidence)
        fake.info["leds"]["matrix"] = dict(w=3, h=4)
        self.assertRefused("cache-stale", lambda: self.adapter.apply_colours(self.frame()))
        self.assertEqual(self.writes(), [])

    def test_timeout_before_or_after_write_is_quarantined_without_replay(self):
        for fault in ("timeout-before-write", "timeout-after-write"):
            fake = WledFake()
            self.ready(fake)
            fake.fault = fault
            self.assertRefused("ambiguous-command", lambda: self.adapter.apply_colours(self.frame()))
            self.assertIsNone(self.adapter.read_frame()["frame"])
            self.assertTrue(self.adapter.observe().ambiguous)
            self.assertEqual(len(self.writes()), 1)

    def test_power_preparation_partial_batch_never_publishes(self):
        self.ready()
        self.fake.state["on"] = False
        posts = []
        def hook(method, path, body):
            if method == "POST":
                posts.append(body)
                if len(posts) == 2: self.fake.fault = "timeout-before-write"
        self.fake.hook = hook
        self.assertRefused("ambiguous-command", lambda: self.adapter.apply_colours(self.frame()))
        self.assertNotIn("i", posts[0]["seg"][0])
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertTrue(self.adapter.observe().ambiguous)

    def test_health_failure_preserves_auth_and_last_complete_layout(self):
        layout = self.ready()
        self.fake.clock.advance(5)
        self.fake.offline = True
        self.adapter.refresh("layout")
        detail = self.adapter.read_layout()
        self.assertEqual((detail.status, detail.reason, detail.revision), ("stale", "device-unreachable", layout.revision))
        self.assertTrue(self.adapter.truth().paired)
        self.assertFalse(self.adapter.truth().reachable)

    def test_failed_authoritative_dispatch_read_revokes_reachability(self):
        self.fake.offline = True
        self.assertRefused("device-unreachable", lambda: self.adapter.set_power(False))
        self.assertFalse(self.adapter.truth().reachable)
        self.assertTrue(self.adapter.truth().paired)
        self.assertEqual(self.writes(), [])

    def test_polls_coalesce_without_renewing_success_times(self):
        self.adapter.refresh("effect-list")
        self.adapter.refresh("current")
        before = len(self.fake.requests)
        observed = self.adapter.read_effects().observed_at
        listed = self.adapter._effects.listed
        for _ in range(5):
            self.adapter.refresh("health")
            self.adapter.refresh("current")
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
        adapter.refresh("health")
        public = json.dumps(dict(truth=as_public(adapter.truth()), layout=adapter.read_layout().envelope("strip"), capture=self.fake.capture()))
        self.assertNotIn("synthetic-private-diagnostic", public)
        for event in self.fake.capture()["events"]:
            self.assertEqual(set(event), {"light", "operation", "at", "points"})


def as_public(value):
    from dataclasses import asdict
    return asdict(value)


class SafetyAndBudgetTests(ErrorAssertions, unittest.TestCase):
    def test_recursive_allowlist_forbids_all_persistent_and_unrelated_keys(self):
        forbidden = ("psave", "pdel", "ps", "pd", "playlist", "pl", "ledmap", "lor", "live", "rb",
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

    def test_transport_paths_are_allowlisted_before_any_binding_call(self):
        fake = WledFake()
        transport = fake.transport()
        for method, path, body in (("POST", "/json/cfg", {}), ("GET", "/json/cfg", None),
                                   ("GET", "/json", None), ("GET", "/presets.json", None),
                                   ("POST", "/json/state", {"psave": 1})):
            word = "bad-request" if path == "/json/state" else "unsupported"
            self.assertRefused(word, lambda: transport.call(method, path, body, deadline=3, is_current=lambda: True, segment_ids=(0,)))
        self.assertEqual(fake.requests, [])

    def test_rate_budget_includes_reads_preparation_and_frames_without_bursts(self):
        fake = grouped_strip()
        adapter = fake.adapter()
        for surface in ("health", "layout", "effect-list", "current"):
            adapter.refresh(surface)
        layout = adapter.read_layout()
        frame = ColourFrame(0, PlaySettings(), tuple(Sample(p["id"], dict(ct=370)) for p in layout.path["points"]), layout.revision)
        adapter.apply_colours(frame)
        adapter.apply_colours(frame)
        adapter.set_power(False)
        times = [r[0] for r in fake.requests]
        self.assertTrue(all(b-a >= .5 for a, b in zip(times, times[1:])))
        bulk = [r[0] for r in fake.requests if r[1] == "POST" and any("i" in s for s in r[3]["seg"])]
        self.assertTrue(all(b-a >= 1 for a, b in zip(bulk, bulk[1:])))

    def test_shared_transport_rejects_concurrent_and_reentrant_operations(self):
        fake = WledFake()
        transport = fake.transport()
        adapter = WledAdapter(AdapterConfig("strip", "wled"), transport=transport)
        adapter.refresh("health")
        before = list(fake.requests)
        with transport.operation():
            self.assertRefused("device-unreachable", lambda: adapter.set_power(False))
            self.assertRefused("device-unreachable", lambda: enter_operation(transport))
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
            self.assertRefused("device-unreachable", lambda: enter_operation(transport))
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
            self.assertRefused("device-unreachable", lambda: transport.call("GET", "/json/info", deadline=3, is_current=lambda: True))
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


class WledConformance(AdapterConformance, unittest.TestCase):
    @staticmethod
    def make_adapter(clock, listed_only):
        return WledFake(clock=clock).adapter(listed_only=listed_only)

    def test_effect_list_and_current_have_independent_windows(self):
        # The reusable memory case assumes zero-duration requests. This real
        # budget fixture advances virtual time while waiting for HTTP slots;
        # measure each exact boundary from its successful observation instead.
        self.adapter.refresh("effect-list")
        self.adapter.refresh("current")
        effects = self.adapter.read_effects()
        self.assertEqual(effects.status, "ready")
        self.assertIsNone(effects.current[0].effect)
        self.assertRefused("bad-request", lambda: self.adapter.play_effect("unknown", PlaySettings()))
        current = self.adapter._effects.observed
        self.assertEqual(self.adapter.read_effects(at=replace(current, mono=current.mono+30)).status, "ready")
        self.assertEqual(self.adapter.read_effects(at=replace(current, mono=current.mono+30.0001)).status, "stale")
        self.clock.advance(30.0001)
        self.adapter.refresh("health")
        result = self.adapter.play_effect(effects.items[0].id, PlaySettings())
        self.assertEqual(result["samples"], [])
        self.assertIsNone(result["sent"]["program"])
        listed = self.adapter._effects.listed
        self.assertTrue(self.adapter._effects.list_valid(replace(listed, mono=listed.mono+900)))
        self.assertFalse(self.adapter._effects.list_valid(replace(listed, mono=listed.mono+900.0001)))
        self.clock.advance(listed.mono+900.0001-self.clock().mono)
        self.adapter.refresh("health")
        self.adapter.refresh("current")
        self.assertEqual(self.adapter._effects.listed, listed)
        self.assertRefused("cache-stale", lambda: self.adapter.play_effect(effects.items[0].id, PlaySettings()))


if __name__ == "__main__":
    unittest.main()
