"""Synthetic device-bounds TV fixtures and staged overlay transactions."""

from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
import json
import unittest
from unittest.mock import patch

from service.adapters.base import DispatchContext, AdapterConfig, AdapterError, Layout, LayoutCache, Moment, revision
from service.adapters.memory import make_memory_adapter
from service.layout_overlay import _points, _position, compose_layout, membership_revision, stage_layout_write, tv_path


def device_layout(*, aspect=1, extras=True):
    adapter = make_memory_adapter("hue", light="area")
    adapter.refresh("health", context=DispatchContext(adapter.clock().mono + 2, lambda: True))
    adapter.refresh("layout", context=DispatchContext(adapter.clock().mono + 2, lambda: True))
    layout = adapter.read_layout()
    geometry, path = deepcopy(layout.geometry), deepcopy(layout.path)
    path["aspect"] = aspect
    if extras:
        for index, role, x, y in ((4, "bottom", .5, .9), (5, "outer", .8, .4)):
            geometry["elements"].append(dict(id=index, kind="play-bar" if role == "bottom" else "bulb",
                                              name="Reference", path_role=role, points=[f"channel:{index}"]))
            geometry["channels"].append(dict(id=index, element=index, x=x, y=0, z=-y,
                                              members=[dict(service=index, index=0, light=index)]))
            path["points"].append(dict(id=f"channel:{index}", x=x, y=y, position=0, placed="device"))
    path = tv_path(geometry, path)
    return Layout("ready", 1000, revision(dict(geometry=geometry, path=path)), None, geometry, path)


class OverlayTests(unittest.TestCase):
    def setUp(self):
        self.config = AdapterConfig("area", "hue")
        self.device = device_layout()

    def refused(self, word, action):
        with self.assertRaises(AdapterError) as caught:
            action()
        self.assertEqual(caught.exception.body(), {"error": word})
        self.assertEqual(str(caught.exception), word)

    def stage(self, points=None, *, overlay=None, **changes):
        effective = compose_layout(self.device, overlay)
        body = dict(contract_version=3, expect=8, light="area", base_revision=effective.revision,
                    points=points if points is not None else [])
        body.update(changes)
        return stage_layout_write(body, config=self.config, library_revision=8, device=self.device, overlay=overlay)

    @staticmethod
    def points(layout):
        return {point["id"]: point for point in layout.path["points"]}

    def test_square_backbone_bottom_bar_outer_light_and_stable_order(self):
        points = self.points(self.device)
        self.assertEqual([points[f"channel:{index}"]["position"] for index in range(4)], [0, .25, .5, .75])
        self.assertEqual(points["channel:4"]["position"], .875)
        self.assertEqual(points["channel:5"]["position"], .6)
        self.assertEqual([point["id"] for point in self.device.path["points"]],
                         ["channel:0", "channel:1", "channel:2", "channel:5", "channel:3", "channel:4"])

    def test_owner_coordinates_round_trip_in_fixed_device_box_and_reset_preview(self):
        before = deepcopy(self.device)
        edit = self.stage([dict(point="channel:0", x=.1234, y=.9876)])
        owner = self.points(edit.layout)["channel:0"]
        self.assertEqual((owner["x"], owner["y"]), (.1234, .9876))
        self.assertEqual(owner["placed"], "owner")
        self.assertEqual(owner["device"], dict(x=0, y=1))
        self.assertEqual(edit.layout.geometry, before.geometry)
        self.assertEqual(edit.layout.path["aspect"], before.path["aspect"])
        self.assertEqual(self.device, before)
        self.assertEqual(edit.overlay, dict(base_geometry=membership_revision(before.geometry),
                                             points=[dict(point="channel:0", x=.1234, y=.9876)]))
        self.assertEqual(set(edit.overlay), {"base_geometry", "points"})
        for point in edit.layout.path["points"]:
            if point["id"] != "channel:0":
                self.assertEqual(point["placed"], "device")
                self.assertNotIn("device", point)

    def test_replace_overlay_omitted_points_revert_and_empty_points_clear(self):
        first = self.stage([dict(point="channel:0", x=.2, y=.8), dict(point="channel:4", x=.1, y=1)])
        second = self.stage([dict(point="channel:5", x=.3, y=.7)], overlay=first.overlay)
        points = self.points(second.layout)
        self.assertEqual((points["channel:0"]["x"], points["channel:0"]["y"]), (0, 1))
        self.assertNotIn("device", points["channel:0"])
        clear = self.stage([], overlay=second.overlay)
        self.assertIsNone(clear.overlay)
        self.assertEqual(clear.layout, self.device)

    def test_reset_restores_bridge_coordinates_without_mutating_cache(self):
        first = self.stage([dict(point="channel:4", x=.2, y=.3)])
        body = dict(contract_version=3, expect=8, light="area", base_revision=first.layout.revision, reset=True)
        edit = stage_layout_write(body, config=self.config, library_revision=8,
                                 device=self.device, overlay=first.overlay)
        self.assertIsNone(edit.overlay)
        self.assertEqual(edit.layout, self.device)
        self.assertEqual(self.stage([]).layout.revision, self.device.revision)
        self.assertEqual(edit.base_revision, 8)  # writer still increments a no-op transaction

    def test_aspect_correct_distances_and_outer_projection_tie(self):
        device = device_layout(aspect=2)
        points = self.points(device)
        self.assertEqual([points[f"channel:{index}"]["position"] for index in range(4)], [0, .1667, .5, .6667])
        self.assertEqual(points["channel:4"]["position"], .8333)
        path = deepcopy(self.device.path)
        for point in path["points"]:
            if point["id"] == "channel:5":
                point.update(x=.5, y=.5)
        positioned = tv_path(self.device.geometry, path)
        self.assertEqual(self.points(replace(self.device, path=positioned))["channel:5"]["position"], .125)

    def test_owner_moves_recompute_positions_but_never_renormalize_or_reorder_backbone(self):
        self.device = device_layout(aspect=2)
        edit = self.stage([dict(point="channel:1", x=.25, y=.125)])
        point = self.points(edit.layout)["channel:1"]
        self.assertEqual((point["x"], point["y"]), (.25, .125))
        self.assertEqual(edit.layout.path["aspect"], 2)
        self.assertNotEqual(point["position"], self.points(self.device)["channel:1"]["position"])
        self.assertEqual(edit.layout.geometry["strip_order"], self.device.geometry["strip_order"])

    def test_positions_round_nearest_even_modulo_one_and_sort_numeric_ties(self):
        edit = self.stage([dict(point="channel:4", x=.0002, y=1)])
        self.assertEqual(self.points(edit.layout)["channel:4"]["position"], 0)
        self.assertEqual([point["id"] for point in edit.layout.path["points"]][:2], ["channel:0", "channel:4"])
        edit = self.stage([dict(point="channel:4", x=.0006, y=1)])
        self.assertEqual(self.points(edit.layout)["channel:4"]["position"], .9999)

    def test_device_property_cannot_be_written_and_exact_closed_actions(self):
        for point in (dict(point="channel:0", x=.2, y=.8, device=dict(x=0, y=1)),
                      dict(point="channel:0", x=.2, y=.8, placed="owner"),
                      dict(point="channel:0", x=.2), dict(point="channel:0", x=True, y=.8),
                      dict(point="channel:0", x=.12345, y=.8), dict(point="channel:0", x=-.0001, y=.8),
                      dict(point="channel:0", x=1.0001, y=.8), dict(point="channel:00", x=0, y=0),
                      dict(point="channel:256", x=0, y=0), dict(point="panel:0", x=0, y=0),
                      dict(point="channel:255", x=0, y=0)):
            with self.subTest(point=point):
                self.refused("bad-request", lambda: self.stage([point]))
        self.refused("bad-request", lambda: self.stage([dict(point="channel:0", x=0, y=0)] * 2))
        self.refused("bad-request", lambda: self.stage(reset=True))
        self.refused("bad-request", lambda: self.stage(extra=True))
        for reset in (False, 1, None):
            body = dict(contract_version=3, light="area", base_revision=self.device.revision, reset=reset)
            self.refused("bad-request", lambda: stage_layout_write(body, config=self.config, library_revision=8,
                                                                    device=self.device))

    def test_conflicts_missing_base_and_unsupported_adapters(self):
        self.refused("stale", lambda: self.stage(expect=7))
        self.refused("stale", lambda: self.stage(base_revision="0" * 64))
        for digest in (None, "A" * 64, "f" * 63, 1):
            self.refused("bad-request", lambda: self.stage(base_revision=digest))
        body = dict(contract_version=3, light="area", base_revision=self.device.revision, points=[])
        for adapter in ("nanoleaf", "lametric-sky", "wled", "pendant"):
            self.refused("unsupported", lambda: stage_layout_write(body, config=AdapterConfig("area", adapter),
                                                                   library_revision=8, device=self.device))
        for status in ("unavailable", "unsupported"):
            self.refused("unsupported", lambda: stage_layout_write(body, config=self.config, library_revision=8,
                                                                    device=Layout(status, reason="home-assistant")))

    def test_listed_only_precedes_malformed_control_and_inactive_direct_layout_is_allowed(self):
        self.refused("listed-only", lambda: stage_layout_write({}, config=replace(self.config, listed_only=True),
                                                              library_revision=8, device=self.device))
        body = dict(contract_version=3, light="area", base_revision=self.device.revision, points=[])
        edit = stage_layout_write(body, config=replace(self.config, mode="home-assistant"),
                                  library_revision=8, device=self.device)
        self.assertEqual(edit.layout, self.device)

    def test_membership_change_invalidates_restored_overlay_without_applying_it(self):
        edit = self.stage([dict(point="channel:0", x=.3, y=.8)])
        changed = deepcopy(self.device.geometry)
        changed["channels"][0]["members"][0]["index"] = 10
        layout = replace(self.device, geometry=changed)
        invalid = compose_layout(layout, edit.overlay)
        self.assertEqual(invalid, Layout("unavailable", reason="invalid-layout"))
        self.assertIsNone(invalid.path)
        missing = dict(edit.overlay, points=[dict(point="channel:255", x=.3, y=.8)])
        self.assertEqual(compose_layout(self.device, missing).reason, "invalid-layout")
        # A stale/mismatched overlay is retained for explicit repair, not silently
        # cleared on a passive read or used against reassigned numeric channels.
        self.assertEqual(edit.overlay["points"][0]["point"], "channel:0")

    def test_device_status_matrix_passes_through_even_with_stored_overlay(self):
        overlay = self.stage([dict(point="channel:0", x=.3, y=.8)]).overlay
        for status, reason in (("unsupported", "home-assistant"), ("unsupported", "not-supported"),
                               ("unavailable", "not-paired"), ("unavailable", "device-unreachable"),
                               ("unavailable", "invalid-layout"), ("unavailable", "size-limit"),
                               ("unavailable", "listed-only")):
            with self.subTest(status=status, reason=reason):
                device = Layout(status, reason=reason)
                result = compose_layout(device, overlay)
                self.assertEqual(result, device)
                self.assertIsNot(result, device)
        missing = replace(self.device, geometry=None)
        self.assertEqual(compose_layout(missing, overlay), missing)

    def test_names_and_coordinate_drift_keep_overlay_device_points_follow_device(self):
        overlay = self.stage([dict(point="channel:0", x=.3, y=.8)]).overlay
        device = deepcopy(self.device)
        device.geometry["elements"][0]["name"] = "Renamed"
        device.geometry["channels"][0]["x"] += .0001
        self.points(device)["channel:0"]["x"] = .0001
        self.points(device)["channel:1"]["x"] = .0002
        result = compose_layout(device, overlay)
        self.assertEqual(result.status, "ready")
        owner = self.points(result)["channel:0"]
        self.assertEqual((owner["x"], owner["y"]), (.3, .8))
        self.assertEqual(owner["device"], dict(x=.0001, y=1))
        self.assertEqual(self.points(result)["channel:1"]["x"], .0002)
        self.assertEqual(result.geometry, device.geometry)
        self.assertNotEqual(result.revision, self.stage([dict(point="channel:0", x=.3, y=.8)]).layout.revision)

    def test_added_removed_points_invalidate_and_reset_repairs_with_current_device_base(self):
        overlay = self.stage([dict(point="channel:0", x=.3, y=.8)]).overlay
        for changed in (device_layout(extras=False), device_layout()):
            if changed.geometry == self.device.geometry:
                changed = deepcopy(changed)
                changed.geometry["channels"][0]["members"][0]["index"] = 10
            changed = replace(changed, revision=revision(dict(geometry=changed.geometry, path=changed.path)))
            with self.subTest(revision=changed.revision):
                self.assertEqual(compose_layout(changed, overlay).reason, "invalid-layout")
                body = dict(contract_version=3, expect=8, light="area", base_revision=changed.revision, reset=True)
                edit = stage_layout_write(body, config=self.config, library_revision=8, device=changed, overlay=overlay)
                self.assertIsNone(edit.overlay)
                self.assertEqual(edit.layout, changed)
                self.refused("stale", lambda: stage_layout_write(dict(body, base_revision="0" * 64),
                             config=self.config, library_revision=8, device=changed, overlay=overlay))
        smaller_overlay = stage_layout_write(dict(contract_version=3, light="area", base_revision=device_layout(extras=False).revision,
                            points=[dict(point="channel:0", x=.3, y=.8)]), config=self.config,
                            library_revision=8, device=device_layout(extras=False)).overlay
        self.assertEqual(compose_layout(self.device, smaller_overlay).reason, "invalid-layout")

    def test_owner_placed_input_is_never_accepted_as_device_layout(self):
        owner = self.stage([dict(point="channel:0", x=.3, y=.8)]).layout
        self.assertEqual(compose_layout(owner), Layout("unavailable", reason="invalid-layout"))
        self.refused("unsupported", lambda: stage_layout_write(dict(contract_version=3, light="area",
                     base_revision=owner.revision, reset=True), config=self.config, library_revision=8, device=owner))

    def test_invalid_overlay_device_repair_base_never_authorizes_points_write(self):
        overlay = self.stage([dict(point="channel:0", x=.3, y=.8)]).overlay
        changed = deepcopy(self.device)
        changed.geometry["channels"][0]["members"][0]["index"] = 10
        changed = replace(changed, revision=revision(dict(geometry=changed.geometry, path=changed.path)))
        self.assertEqual(compose_layout(changed, overlay).reason, "invalid-layout")
        for points in ([], [dict(point="channel:0", x=.4, y=.8)]):
            with self.subTest(points=points):
                body = dict(contract_version=3, light="area", base_revision=changed.revision, points=points)
                self.refused("unsupported", lambda: stage_layout_write(body, config=self.config,
                             library_revision=8, device=changed, overlay=overlay))

    def test_numeric_tie_order_includes_channel_nine_and_ten(self):
        device = deepcopy(self.device)
        for index in (10, 9):
            device.geometry["elements"].append(dict(id=index, kind="bulb", name="Reference",
                                                    path_role="outer", points=[f"channel:{index}"]))
            device.path["points"].append(dict(id=f"channel:{index}", x=0, y=1, position=0, placed="device"))
        tied = [p["id"] for p in tv_path(device.geometry, device.path)["points"] if p["position"] == 0]
        self.assertEqual(tied, ["channel:0", "channel:9", "channel:10"])

    def test_rounding_uses_numeric_value_without_decimal_string_double_rounding(self):
        for value, expected in ((.12345, .1235), (.00015, .0001),
                                (Decimal(".12345"), .1234), (Decimal(".12355"), .1236)):
            self.assertEqual(_position(value), expected)

    def test_stale_data_keeps_timestamp_reason_and_hash_without_extending_validity(self):
        cache = LayoutCache(self.device.geometry, self.device.path, Moment(1000, 0), failed=True)
        stale = cache.read(Moment(2000, 1000))
        edit = self.stage([dict(point="channel:0", x=.1, y=.9)])
        result = compose_layout(stale, edit.overlay)
        self.assertEqual((result.status, result.observed_at, result.reason), ("stale", 1000, "device-unreachable"))
        later = compose_layout(replace(stale, observed_at=3000), edit.overlay)
        self.assertEqual(result.revision, later.revision)

    def test_raw_body_limits_lexical_precision_and_surrogate_boundary(self):
        body = dict(contract_version=3, light="area", base_revision=self.device.revision, points=[])
        raw = json.dumps(body).encode()
        stage_layout_write(raw + b" " * (16384 - len(raw)), config=self.config,
                           library_revision=8, device=self.device)
        self.refused("size-limit", lambda: stage_layout_write(raw + b" " * (16385 - len(raw)), config=self.config,
                                                              library_revision=8, device=self.device))
        for coordinates in ('"x":1e-1,"y":0', '"x":0.10000,"y":0', '"x":NaN,"y":0',
                            '"x":0,"x":1,"y":0'):
            raw = ('{"contract_version":3,"light":"area","base_revision":"' + self.device.revision
                   + '","points":[{"point":"channel:0",' + coordinates + '}]}').encode()
            self.refused("bad-request", lambda: stage_layout_write(raw, config=self.config,
                                                                    library_revision=8, device=self.device))

    def test_zero_perimeter_is_refused_and_coincident_vertices_add_zero_length(self):
        points = [dict(point=f"channel:{index}", x=.5, y=.5) for index in range(4)]
        self.refused("unsupported", lambda: self.stage(points))
        edit = self.stage([dict(point="channel:1", x=0, y=1)])
        placed = self.points(edit.layout)
        self.assertEqual(placed["channel:0"]["position"], placed["channel:1"]["position"])
        self.assertEqual(placed["channel:0"]["position"], 0)

    def test_ambiguous_or_missing_backbone_is_refused(self):
        for order in ([], ["channel:0"], ["channel:0", "channel:1", "channel:1"],
                      ["channel:0", "channel:1", "channel:2", "channel:4"]):
            geometry = dict(self.device.geometry, strip_order=order)
            self.refused("unsupported", lambda: tv_path(geometry, self.device.path))

    def test_more_than_256_points_and_overlarge_complete_answer_fail_closed(self):
        points = [dict(point=f"channel:{i}", x=0, y=0) for i in range(257)]
        with patch("service.layout_overlay._channel") as channel_check:
            self.refused("bad-request", lambda: _points(points, {p["point"] for p in points}))
            channel_check.assert_not_called()  # cap checked before membership/grammar
        self.assertEqual(len(_points(points[:256], {p["point"] for p in points})), 256)
        # Synthetic already-validated metadata expansion demonstrates that the
        # complete response is checked; no point truncation is permitted.
        geometry = deepcopy(self.device.geometry)
        geometry["channels"][0]["members"] *= 6000
        result = compose_layout(replace(self.device, geometry=geometry))
        self.assertEqual(result, Layout("unavailable", reason="size-limit"))

    def test_staging_is_detached_and_has_no_effect_until_library_publication(self):
        source = deepcopy(self.device)
        edit = self.stage([dict(point="channel:0", x=.1, y=.9)])
        # Simulated writer refusal discards edit; committed projection stays old.
        self.assertEqual(compose_layout(self.device), source)
        self.assertEqual(self.device, source)
        edit.overlay["points"][0]["x"] = .7
        self.assertEqual(self.points(edit.layout)["channel:0"]["x"], .1)


if __name__ == "__main__":
    unittest.main()
