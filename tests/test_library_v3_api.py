"""Real APIv3 + durable storage integration, using guarded in-memory adapters."""

from copy import deepcopy
from itertools import count
import json
import subprocess
import sys
import unittest

from service.api_v3 import APIv3, handle_request
from service import library_v3 as lib
import test_api_v3 as boundary
import test_library_v3 as fixture


class IntegrationTests(fixture.Base):
    def setUp(self):
        super().setUp()
        self.fake = None
        self.counter = 0
        self.addCleanup(self.close)
        self.restart()

    def close(self):
        if hasattr(self, "api"):
            self.api.close()
        fixture.settle(self.library)
        if self.fake:
            self.fake.close()
            self.fake = None

    def restart(self):
        if self.fake:
            self.close()
        self.fake = boundary.fake.Runtime()
        self.store = lib.SnapshotStore(self.directory)
        self.library = lib.Library(self.store, boundary.fake.factory_catalogue,
            configs=[entry.config.adapter for entry in self.fake.registry],
            clock=lambda: self.fake.clock().wall)
        identifiers = count(1)
        self.api = APIv3(self.fake.registry, self.library, clock=self.fake.clock,
            layouts=lib.Layouts(), id_factory=lambda: "mine-" + format(next(identifiers), "016x"),
            read_guard=lambda light, *, at: getattr(self.fake.registry.get(light).adapter, "guard_observation", None))

    def get(self, path="/api/status"):
        return handle_request(self.api, boundary.request(path))

    def post(self, path, **value):
        self.counter += 1
        value.setdefault("expect", self.library.view()["library_revision"])
        return handle_request(self.api, boundary.request(path, dict(contract_version=3, **value), counter=self.counter))

    def test_stop_then_library_write_with_high_precision_wall(self):
        stopped_at = 1700000000.123456
        self.fake.clock.wall = stopped_at
        # Playback routes do not take the library helper's expect field.
        for path, value in (("/api/start", {}), ("/api/stop", dict(look="off"))):
            self.counter += 1
            code, result = handle_request(self.api, boundary.request(path,
                dict(contract_version=3, light="strip", **value), counter=self.counter))
            self.assertEqual(code, 200, result)
        code, result = self.post("/api/scenes/create", scene=fixture.inherited.still_scene())
        self.assertEqual(code, 201, result)
        expected = dict(at=stopped_at, reason="user", look="off")
        self.assertEqual(self.disk()["light_states"]["strip"]["last_end"], expected)
        self.restart()
        self.assertFalse(self.library.invalid)
        self.assertEqual(self.library.runtime()["strip"]["last_end"], expected)
        playback = next(light["playback"] for light in self.get()[1]["lights"] if light["id"] == "strip")
        self.assertEqual(playback["last_end"], dict(expected, at=round(stopped_at, 4)))
        self.assertFalse(playback["running"])
        self.assertTrue(any(scene["id"] == result["id"] for scene in self.get()[1]["programs"]))

    def test_scenes_targets_and_overlay_survive_fresh_controller_and_library(self):
        code, result = self.post("/api/scenes/create", scene=fixture.inherited.still_scene())
        self.assertEqual(code, 201)
        sid = result["id"]
        self.assertEqual(result["status"]["library_revision"], 1)
        target = dict(source="colours", **{k: deepcopy(v) for k, v in fixture.inherited.scene().items() if k != "name"})
        self.assertEqual(self.post("/api/scenes/targets", id=sid,
            targets={"pendant": {"source": "self"}, "area": target})[0], 200)
        self.assertEqual(self.post("/api/scenes/target", id=sid, light="strip",
                                  target={"source": "effect", "effect": "wled:1"})[0], 200)
        before_layout = self.get("/api/lights/area/layout")[1]["layout"]
        point_id = before_layout["path"]["points"][0]["id"]
        placement = dict(point=point_id, x=.1234, y=.5678)
        self.assertEqual(self.post("/api/lights/layout", light="area",
            base_revision=before_layout["revision"], points=[placement])[0], 200)
        expected_targets = self.get(f"/api/scenes/{sid}/targets")[1]
        expected_layout = self.get("/api/lights/area/layout")[1]
        revision = self.library.view()["library_revision"]
        self.assertEqual(revision, 4)
        self.restart()
        self.assertEqual(self.get(f"/api/scenes/{sid}/targets"), (200, expected_targets))
        self.assertEqual(self.get("/api/lights/area/layout"), (200, expected_layout))
        self.assertTrue(any(p["id"] == sid for p in self.get()[1]["programs"]))
        status = self.get()[1]
        self.assertEqual(status["library_revision"], revision)
        self.assertFalse(status["library_pending"])
        self.assertTrue(all(not light["playback"]["running"] for light in status["lights"]))
        self.assertTrue(all(light["playback"]["now"]["sent"] is None for light in status["lights"]))
        self.assertIsNone(self.get("/api/house/status")[1]["run"])
        restored = self.get("/api/lights/area/layout")[1]["layout"]
        moved = next(p for p in restored["path"]["points"] if p["id"] == point_id)
        self.assertEqual((moved["x"], moved["y"], moved["placed"]), (.1234, .5678, "owner"))
        # Also prove process isolation, beyond rebuilding controller objects.
        script = '''
import json, sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd() / "tests"))
import test_api_v3 as boundary
from service.api_v3 import APIv3, handle_request
from service.library_v3 import Library, SnapshotStore, Layouts
runtime = boundary.fake.Runtime()
try:
    library = Library(SnapshotStore(sys.argv[1]), boundary.fake.factory_catalogue,
        configs=[e.config.adapter for e in runtime.registry], clock=lambda: runtime.clock().wall)
    api = APIv3(runtime.registry, library, clock=runtime.clock, layouts=Layouts())
    targets = handle_request(api, boundary.request("/api/scenes/" + sys.argv[2] + "/targets"))
    layout = handle_request(api, boundary.request("/api/lights/area/layout"))
    status = handle_request(api, boundary.request("/api/status"))[1]
    assert not status["library_pending"]
    assert all(not e["playback"]["running"] for e in status["lights"])
    print(json.dumps(dict(targets=targets, layout=layout)))
finally:
    runtime.close()
'''
        process = subprocess.run([sys.executable, "-B", "-c", script, str(self.directory), sid],
                                 capture_output=True, timeout=10)
        self.assertEqual(process.returncode, 0, process.stderr.decode())
        independent = json.loads(process.stdout)
        self.assertEqual(independent["targets"], [200, expected_targets])
        self.assertEqual(independent["layout"], [200, expected_layout])

    def test_all_library_routes_share_revision_root_layers_preserve_maps(self):
        self.assertEqual(self.post("/api/scenes/target", id="rainbow", light="area", target={"source": "self"})[0], 200)
        expected = deepcopy(self.library.view()["scene_targets"]["rainbow"])
        self.assertEqual(self.post("/api/scenes/override", id="rainbow", scene=fixture.inherited.still_scene())[0], 200)
        self.assertEqual(self.post("/api/scenes/hide", id="rainbow")[0], 200)
        self.restart()
        hidden = self.get()[1]["hidden_programs"]
        self.assertTrue(any(p["id"] == "rainbow" and p["edited"] for p in hidden))
        self.assertEqual(self.get("/api/scenes/rainbow/targets")[1]["targets"], expected)
        self.assertEqual(self.post("/api/scenes/reset", id="rainbow")[0], 200)
        self.assertEqual(self.post("/api/scenes/restore", id="rainbow")[0], 200)
        self.assertEqual(self.post("/api/favourites", favourites=fixture.v2.default_favourites())[0], 200)
        self.assertEqual(self.post("/api/chosen", chosen="6")[0], 200)
        self.assertEqual(self.post("/api/chosen", light="area", chosen="2")[0], 200)
        self.assertEqual(self.post("/api/lights/participation", light="area", enabled=False)[0], 200)
        self.assertEqual(self.post("/api/lights/connection", light="strip", mode="home-assistant", fallback=False)[0], 200)
        self.assertEqual(self.library.view()["library_revision"], 10)
        self.restart()
        status = self.get()[1]
        self.assertEqual(status["chosen"], "6")
        area = next(light for light in status["lights"] if light["id"] == "area")
        self.assertEqual(area["playback"]["chosen"], "2")
        self.assertFalse(area["house_enabled"])
        self.assertEqual(next(light for light in status["lights"] if light["id"] == "strip")["mode"], "home-assistant")
        self.assertEqual(self.get("/api/scenes/rainbow/targets")[1]["targets"], expected)

    def test_failed_create_returns_no_id_and_counter_stays_consumed(self):
        for point in ("before-file-fsync", "after-replace", "before-directory-fsync"):
            with self.subTest(point=point):
                before = self.library.view()
                failed = []
                def fail(stage):
                    if stage == point and not failed:
                        failed.append(True)
                        raise OSError()
                self.store.checkpoint = fail
                self.assertEqual(self.post("/api/scenes/create", scene=fixture.inherited.still_scene()),
                                 (500, {"error": "persistence-failed"}))
                fixture.settle(self.library)
                self.assertEqual(self.library.view(), before)
                replay = boundary.request("/api/scenes/create", dict(contract_version=3, expect=0,
                    scene=fixture.inherited.still_scene()), counter=self.counter)
                self.assertEqual(handle_request(self.api, replay), (409, {"error": "stale"}))
                self.assertEqual(self.get()[1]["library_revision"], 0)
                self.assertEqual(len(self.get()[1]["programs"]), 31)
        self.store.checkpoint = lambda _: None
        self.assertEqual(self.post("/api/scenes/create", scene=fixture.inherited.still_scene())[0], 201)
        self.assertEqual(len(self.get()[1]["programs"]), 32)

    def test_stale_expect_consumes_counter_and_does_not_change_any_light(self):
        self.assertEqual(self.post("/api/chosen", chosen="5", expect=0)[0], 200)
        before = self.get()[1]
        self.assertEqual(self.post("/api/chosen", chosen="6", expect=0), (409, {"error": "stale"}))
        replay = boundary.request("/api/chosen", dict(contract_version=3, expect=1, chosen="6"), counter=self.counter)
        self.assertEqual(handle_request(self.api, replay), (409, {"error": "stale"}))
        self.assertEqual(self.get()[1], before)

    def test_obsolete_overlay_restores_invalid_instead_of_applying_to_new_members(self):
        layout = self.get("/api/lights/area/layout")[1]["layout"]
        point = layout["path"]["points"][0]["id"]
        self.assertEqual(self.post("/api/lights/layout", light="area", base_revision=layout["revision"],
                                  points=[dict(point=point, x=.3, y=.4)])[0], 200)
        disk = self.disk()
        disk["layout_overlays"]["area"]["base_geometry"] = "0" * 64
        self.write(disk)
        self.restart()
        restored = self.get("/api/lights/area/layout")[1]["layout"]
        self.assertEqual((restored["status"], restored["reason"]), ("unavailable", "invalid-layout"))
        self.assertIsNone(restored["path"])
        area = next(light for light in self.get()[1]["lights"] if light["id"] == "area")
        self.assertFalse(area["capabilities"]["spatial"])
        # Explicit Reset is the repair path, guarded by current base and expect.
        device = self.api.registry.get("area").adapter.read_layout(at=self.fake.clock())
        from service.layout_overlay import compose_layout
        base = compose_layout(device).revision
        self.assertEqual(self.post("/api/lights/layout", light="area", base_revision=base, reset=True)[0], 200)
        self.assertNotIn("area", self.disk()["layout_overlays"])

    def test_maximum_status_reservation_stays_below_unconditional_bound(self):
        self.assertLessEqual(self.api.status_size_reservation(lights=16), 131072)


if __name__ == "__main__":
    unittest.main()
