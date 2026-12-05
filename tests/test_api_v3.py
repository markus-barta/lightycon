"""Pure v3 route and safety tests; no socket or real transport is constructed."""

from copy import deepcopy
from dataclasses import replace
import importlib.util
import json
from pathlib import Path
import unittest

from service.api_v3 import (APIv3, AdapterError, MAX_REVISION, POST_ROUTES,
                            MemoryLibrary, encode_response, parse_body)
from service.adapters.base import Layout, Moment, revision

SPEC = importlib.util.spec_from_file_location("core_fake_v3", Path(__file__).parent / "fakes/lights_fake_v3.py")
fake = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(fake)


def request(path="/api/status", value=None, *, method=None, counter=1, client="0123456789abcdef", raw=None):
    method = method or ("POST" if value is not None or raw is not None else "GET")
    body = raw if raw is not None else json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode() if value is not None else b""
    headers = [("Host", "127.0.0.1"), ("Origin", "http://127.0.0.1"), ("Sec-Fetch-Site", "same-origin")]
    if method == "POST":
        headers += [("X-Farbspiel", "1"), ("Content-Type", "application/json"), ("Content-Length", str(len(body)))]
        if counter is not None:
            headers.append(("X-Farbspiel-Op", client + "." + str(counter)))
    return dict(method=method, path=path, peer="127.0.0.1", headers=headers, body=body)


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.runtime = fake.Runtime()
        self.addCleanup(self.runtime.close)
        self.api = self.runtime.api
        self.counter = 0

    def post(self, path, **value):
        self.counter += 1
        return self.api.handle(request(path, dict(contract_version=3, **value), counter=self.counter))

    def get(self, path="/api/status"):
        return self.api.handle(request(path))

    def adapter(self, light):
        return self.runtime.registry.get(light).adapter

    def error(self, path, word, code, **value):
        self.assertEqual(self.post(path, **value), (code, {"error": word}))

    def test_exact_status_aliases_and_summaries(self):
        code, status = self.get()
        self.assertEqual(code, 200)
        expected = {"contract_version", "library_revision", "library_pending", "running", "started_at", "ends_at", "server_time",
            "last_end", "settings", "now", "lamps", "mqtt", "programs", "hidden_programs", "favourites", "chosen", "lights"}
        self.assertEqual(status.keys(), expected)
        self.assertIs(type(status["contract_version"]), int)
        self.assertEqual(status["contract_version"], 3)
        self.assertEqual([l["id"] for l in status["lights"]], ["pendant", "area", "panels", "panels-listed", "sky", "strip", "strip-listed"])
        self.assertEqual(len(status["programs"]), 31)
        self.assertTrue(all("targets" not in p for p in status["programs"]))
        for key, value in status["lights"][0]["playback"].items():
            self.assertEqual(status[key], value)
        for light in status["lights"]:
            lid = light["id"]
            self.assertEqual(light["playback"]["settings"]["light"], lid)
            self.assertEqual(len(light["playback"]["favourites"]), 6)
            layout = self.get(f"/api/lights/{lid}/layout")[1]["layout"]
            self.assertEqual(light["layout"], {k: v for k, v in layout.items() if k not in ("geometry", "path")})
            effects = self.get(f"/api/lights/{lid}/effects")[1]["effects"]
            self.assertEqual(light["effects"], dict({k: v for k, v in effects.items() if k not in ("items", "current")}, count=len(effects["items"])))
        self.assertNotIn("light.reference", encode_response(status).decode())
        status["lights"][0]["playback"]["settings"]["round"] = 1
        self.assertEqual(self.get()[1]["settings"]["round"], 48)

    def test_passive_reads_never_refresh_pair_or_dispatch(self):
        before = self.runtime.capture()
        for path in ("/api/status", "/api/house/status", "/api/scenes/rainbow/targets", "/api/lights/area/layout", "/api/lights/sky/effects", "/api/lights/strip/frame"):
            self.assertEqual(self.get(path)[0], 200)
        self.assertEqual(self.runtime.capture(), before)
        self.assertEqual(self.get("/api/lights/pendant/frame"), (400, {"error": "unsupported"}))

    def test_exact_method_path_and_boundary_refusals(self):
        for method, code in (("OPTIONS", 403), ("HEAD", 501), ("PUT", 501), ("PATCH", 501), ("DELETE", 501), ("TRACE", 501)):
            with self.subTest(method=method):
                self.assertEqual(self.api.handle(request(method=method)), (code, {"error": "bad-request"}))
        for path, code in (("/api/capabilities", 404), ("/api/start", 404), ("/api/status/", 404), ("/api/status?version=3", 400), ("/api/status#fragment", 400), ("/__fake/control", 404)):
            self.assertEqual(self.get(path), (code, {"error": "bad-request"}))
        for key, value in (("peer", "192.0.2.1"), ("peer", "localhost")):
            r = request()
            r[key] = value
            self.assertEqual(self.api.handle(r), (403, {"error": "bad-request"}))
        for header in (("Host", "192.0.2.1"), ("Origin", "http://192.0.2.1"), ("Sec-Fetch-Site", "cross-site")):
            r = request()
            r["headers"] = [h for h in r["headers"] if h[0] != header[0]] + [header]
            self.assertEqual(self.api.handle(r), (403, {"error": "bad-request"}))
        r = request()
        r["headers"].append(("Host", "127.0.0.1"))
        self.assertEqual(self.api.handle(r), (403, {"error": "bad-request"}))

    def test_duplicate_keys_surrogates_nonfinite_and_decimal_lexemes(self):
        bad = [b'{"contract_version":3,"round":2,"round":3}', b'{"contract_version":3,"round":NaN}',
               b'{"contract_version":3,"program":"\\ud800"}', b'{"contract_version":3,"round":2e1}',
               b'{"contract_version":3,"offset":0.00001}', b'[]', b'null', b'\xff',
               b'{"scene":{"name":"A","name":"B"}}']
        for raw in bad:
            with self.subTest(raw=raw):
                self.assertEqual(self.api.handle(request("/api/settings", raw=raw)), (400, {"error": "bad-request"}))
        # Parsing refusals must not consume the operation.
        self.assertEqual(self.post("/api/settings", round=2)[0], 200)

    def test_closed_versions_fields_and_exact_integer_rules(self):
        for version in (None, True, 3.0, "3", 2, 4):
            self.counter += 1
            self.assertEqual(self.api.handle(request("/api/start", dict(contract_version=version), counter=self.counter)), (400, {"error": "bad-request"}))
        self.error("/api/settings", "bad-request", 400, round=True)
        self.error("/api/settings", "bad-request", 400, round=2.0)
        self.error("/api/start", "bad-request", 400, targets={})
        self.error("/api/settings", "bad-request", 400, room="Reference")
        self.error("/api/start", "bad-request", 400, expect=0)

    def test_body_and_header_limits_before_consumption(self):
        for path, size in (("/api/start", 1025), ("/api/favourites", 4097), ("/api/scenes/target", 1025), ("/api/scenes/targets", 16385), ("/api/lights/layout", 16385)):
            self.assertEqual(self.api.handle(request(path, raw=b" " * size)), (400, {"error": "size-limit"}))
        for header in (("Content-Length", "1,1"), ("Content-Length", "00000"), ("Transfer-Encoding", "chunked"), ("Content-Type", "text/plain")):
            r = request("/api/start", {"contract_version": 3})
            r["headers"] = [h for h in r["headers"] if h[0] != header[0]] + [header]
            self.assertEqual(self.api.handle(r), (400, {"error": "bad-request"}))
        for name in ("X-Farbspiel", "Content-Length", "Content-Type", "X-Farbspiel-Op"):
            r = request("/api/start", {"contract_version": 3})
            r["headers"] += [next(h for h in r["headers"] if h[0] == name)]
            self.assertEqual(self.api.handle(r)[0], 403 if name == "X-Farbspiel" else 400)
        self.assertEqual(self.post("/api/start")[0], 200)

    def test_legacy_is_strict_and_answers_v3(self):
        for path, raw in (("/api/start", b""), ("/api/start", b"{}"), ("/api/settings", b'{"round":8}'), ("/api/stop", b'{"look":"warm"}')):
            self.counter += 1
            code, status = self.api.handle(request(path, raw=raw, counter=self.counter))
            self.assertEqual(code, 200)
            self.assertEqual(status["contract_version"], 3)
        for path, value in (("/api/start", {"light": "pendant"}), ("/api/settings", {"round": 2}), ("/api/settings", {"duration": 1}), ("/api/settings", {"transition": 100}), ("/api/chosen", {"chosen": "4"})):
            self.counter += 1
            self.assertEqual(self.api.handle(request(path, value, counter=self.counter))[0], 400)

    def test_operation_lanes_shared_across_lights_and_new_header_required(self):
        r = request("/api/start", {"contract_version": 3, "light": "strip"})
        self.assertEqual(self.api.handle(r)[0], 200)
        r["body"] = r["body"].replace(b"strip", b"panels")
        r["headers"] = [(k, str(len(r["body"]))) if k == "Content-Length" else (k, v) for k, v in r["headers"]]
        self.assertEqual(self.api.handle(r), (409, {"error": "stale"}))
        self.assertEqual(self.api.handle(request("/api/settings", {"contract_version": 3}, counter=1))[0], 200)
        self.assertEqual(self.api.handle(request("/api/chosen", {"contract_version": 3, "chosen": "4"}, counter=1))[0], 200)
        for path, value in (("/api/pairing/start", {"light": "strip"}), ("/api/effects/play", {"light": "strip", "effect": "wled:0"}), ("/api/house/start", {"program": "rainbow"})):
            self.assertEqual(self.api.handle(request(path, dict(contract_version=3, **value), counter=None)), (400, {"error": "bad-request"}))

    def test_semantic_refusals_consume_but_parse_and_route_errors_do_not(self):
        value = dict(contract_version=3, round=1)
        self.assertEqual(self.api.handle(request("/api/settings", value)), (400, {"error": "bad-request"}))
        self.assertEqual(self.api.handle(request("/api/settings", dict(contract_version=3, round=8))), (409, {"error": "stale"}))
        self.assertEqual(self.api.handle(request("/unknown", dict(contract_version=3), counter=2))[0], 404)
        self.assertEqual(self.api.handle(request("/api/settings", dict(contract_version=3, round=8), counter=2))[0], 200)

    def test_pairing_deadline_first_202_and_no_library_revision(self):
        a = self.adapter("area")
        a.fault(unauthorized=True)
        a.refresh("health")
        self.assertEqual(self.post("/api/pairing/start", light="area"), (202, dict(contract_version=3, paired=False)))
        self.runtime.clock.advance(29)
        self.assertEqual(self.post("/api/pairing/start", light="area")[0], 202)
        self.runtime.clock.advance(1)
        self.assertFalse(self.runtime.pairing.complete(a.config.credential_owner))
        self.assertFalse(a.pairing_status())
        self.assertEqual(self.get()[1]["library_revision"], 0)
        a.refresh("health")
        self.assertEqual(self.post("/api/pairing/start", light="area")[0], 202)
        self.assertTrue(self.runtime.pairing.complete(a.config.credential_owner))
        self.assertEqual(self.post("/api/pairing/start", light="area"), (200, dict(contract_version=3, paired=True)))

    def test_pairing_all_modes_and_failed_storage(self):
        for light in ("pendant", "area", "panels", "sky", "strip"):
            self.assertEqual(self.post("/api/pairing/start", light=light), (200, dict(contract_version=3, paired=True)))
        self.adapter("strip").fault(offline=True)
        self.assertEqual(self.post("/api/pairing/start", light="strip")[0], 200)
        self.adapter("pendant").fault(unauthorized=True)
        self.error("/api/pairing/start", "not-paired", 503, light="pendant")
        self.adapter("sky").fault(unauthorized=True)
        self.error("/api/pairing/start", "needs-secret", 503, light="sky")
        self.adapter("panels").fault(unauthorized=True)
        self.assertEqual(self.post("/api/pairing/start", light="panels")[0], 202)
        self.runtime.pairing.store = lambda *a, **k: False
        self.assertFalse(self.runtime.pairing.complete(self.adapter("panels").config.credential_owner))
        self.assertFalse(self.adapter("panels").pairing_status())

    def test_pairing_owner_lane_is_shared_only_by_credential_owner(self):
        # A valid higher refusal in one owner's lane does not stale another.
        self.assertEqual(self.api.handle(request("/api/pairing/start", dict(contract_version=3, light="area"), counter=5))[0], 200)
        self.assertEqual(self.api.handle(request("/api/pairing/start", dict(contract_version=3, light="panels"), counter=1))[0], 200)
        self.assertEqual(self.api.handle(request("/api/pairing/start", dict(contract_version=3, light="area"), counter=4)), (409, {"error": "stale"}))

    def test_listed_only_all_addressed_routes_zero_mutation(self):
        favs = self.get()[1]["favourites"]
        for light in ("panels-listed", "strip-listed"):
            before = list(self.adapter(light).events)
            generation = self.api.generations[light]
            cases = (("/api/settings", {"round": 24}), ("/api/start", {}), ("/api/stop", {"look": "off"}),
                ("/api/favourites", {"favourites": favs}), ("/api/chosen", {"chosen": "4"}),
                ("/api/lights/connection", {"mode": "home-assistant"}), ("/api/lights/participation", {"enabled": True}),
                ("/api/lights/layout", {"base_revision": "f" * 64, "reset": True}),
                ("/api/pairing/start", {}), ("/api/effects/play", {"effect": "wled:0"}))
            for path, data in cases:
                with self.subTest(light=light, path=path):
                    self.error(path, "listed-only", 400, light=light, **data)
            self.assertEqual(self.adapter(light).events, before)
            self.assertEqual(self.api.generations[light], generation)
            status = next(l for l in self.get()[1]["lights"] if l["id"] == light)
            self.assertEqual(status["state"], "listed-only")
            self.assertFalse(status["house_enabled"])
            self.assertTrue(all(status["capabilities"][k] is False for k in ("on_off", "colour", "effects", "spatial")))

    def test_cached_preflight_stale_unknown_size_and_stop_independence(self):
        self.runtime.clock.advance(901)
        for light in self.runtime.registry:
            light.adapter.refresh("health")
        self.error("/api/start", "cache-stale", 503, light="strip")
        self.error("/api/effects/play", "cache-stale", 503, light="strip", effect="wled:0")
        self.assertEqual(self.post("/api/stop", light="strip", look="off")[0], 200)
        self.adapter("strip").refresh("layout")
        self.assertEqual(self.post("/api/start", light="strip")[0], 200)
        self.adapter("strip").read_layout = lambda **kwargs: Layout("unavailable", reason="size-limit")
        self.error("/api/start", "layout-size-limit", 400, light="strip")
        self.assertEqual(self.post("/api/stop", light="strip", look="off")[0], 200)

    def test_unknown_current_and_stale_current_allow_fresh_list_effect(self):
        adapter = self.adapter("strip")
        adapter._effects = replace(adapter._effects, unknown_current=True)
        self.assertEqual(self.post("/api/effects/play", light="strip", effect="wled:0")[0], 200)
        self.runtime.clock.advance(31)
        adapter.refresh("health")
        self.assertEqual(self.post("/api/effects/play", light="strip", effect="wled:0")[0], 200)
        self.error("/api/effects/play", "bad-request", 400, light="strip", effect={"id": "wled:0", "name": "Reference"})

    def test_stop_cancels_even_when_guard_refuses_and_never_uses_caches(self):
        self.assertEqual(self.post("/api/start", light="area")[0], 200)
        self.adapter("area").fault(external_sync=True)
        before = list(self.adapter("area").events)
        self.error("/api/stop", "syncing", 409, light="area", look="default")
        self.assertFalse(self.api.playbacks["area"]["running"])
        self.assertEqual(before, self.adapter("area").events)

    def test_settings_select_defaults_atomic_phase_and_timer(self):
        self.assertEqual(self.post("/api/start", light="strip")[0], 200)
        started = self.api.playbacks["strip"]["started_at"]
        self.runtime.clock.advance(12)
        self.assertEqual(self.post("/api/settings", light="strip", program="sea", transition=23, round=24)[0], 200)
        p = self.get()[1]["lights"][-2]["playback"]
        self.assertEqual(p["now"]["phase"], .25)
        self.assertEqual(p["settings"]["transition"], 23)
        self.assertEqual(p["settings"]["plays"], "pingpong")
        self.assertEqual(p["started_at"], started)
        before = deepcopy(self.api.playbacks["strip"])
        self.error("/api/settings", "bad-request", 400, light="strip", brightness=1, offset=360)
        self.assertEqual(before, self.api.playbacks["strip"])
        self.assertEqual(self.get()[1]["library_revision"], 0)

    def test_native_effect_preserves_selection_and_frame_matches_status(self):
        code, status = self.post("/api/effects/play", light="strip", effect="wled:0")
        self.assertEqual(code, 200)
        p = next(l for l in status["lights"] if l["id"] == "strip")["playback"]
        self.assertEqual(p["settings"]["program"], "rainbow")
        self.assertEqual(p["playing"], "effect")
        frame = self.get("/api/lights/strip/frame")[1]["frame"]
        self.assertEqual(frame["sent"], p["now"]["sent"])
        self.assertIsNone(frame["sent"]["program"])
        self.assertEqual(frame["samples"], [])
        hashed = deepcopy(frame)
        digest = hashed["sent"].pop("frame")
        self.assertEqual(digest, revision(hashed))
        self.assertEqual(self.post("/api/stop", light="strip", look="off")[0], 200)
        self.assertIsNone(self.get("/api/lights/strip/frame")[1]["frame"])

    def test_scene_crud_all_routes_and_no_implicit_selection(self):
        scene = dict(name="Reference", kind="still", colours=[{"ct": 370}, {"ct": 455}], tempo=None,
                     bri=50, transition=0, plays="loop", direction="forward")
        code, result = self.post("/api/scenes/create", scene=scene, expect=0)
        self.assertEqual(code, 201)
        sid = result["id"]
        self.assertEqual(result["status"]["settings"]["program"], "rainbow")
        self.assertEqual(self.get(f"/api/scenes/{sid}/targets")[1]["targets"], {"pendant": {"source": "self"}})
        for path, data in (("update", dict(id=sid, scene=dict(scene, name="Changed"))),
                           ("override", dict(id="sea", scene=scene)), ("reset", dict(id="sea")),
                           ("hide", dict(id="sea")), ("restore", dict(id="sea")), ("delete", dict(id=sid))):
            self.assertEqual(self.post("/api/scenes/" + path, **data)[0], 200)
        self.assertEqual(self.get()[1]["library_revision"], 7)
        self.error("/api/scenes/create", "bad-request", 400, scene=dict(scene, targets={}))
        self.error("/api/scenes/update", "bad-request", 400, id="sea", scene=scene)

    def test_revision_noops_stale_expect_and_disk_refusal(self):
        self.assertEqual(self.post("/api/chosen", chosen="4", expect=0)[1]["library_revision"], 1)
        self.error("/api/chosen", "stale", 409, chosen="4", expect=0)
        self.runtime.library.fault = "disk-after-replace"
        self.error("/api/chosen", "persistence-failed", 500, chosen="5", expect=1)
        status = self.get()[1]
        self.assertEqual((status["library_revision"], status["chosen"], status["library_pending"]), (1, "4", False))
        disk = json.loads((self.runtime.library.directory / "snapshot.json").read_text())
        self.assertEqual(disk["library_revision"], 1)

    def test_targets_patch_full_map_orphan_rules_and_edited(self):
        self.assertEqual(self.post("/api/scenes/target", id="rainbow", light="strip", target={"source": "self"})[0], 200)
        mapping = self.get("/api/scenes/rainbow/targets")[1]
        self.assertEqual(mapping["targets"]["strip"], {"source": "self"})
        self.assertTrue(next(p for p in self.get()[1]["programs"] if p["id"] == "rainbow")["edited"])
        self.error("/api/scenes/target", "bad-request", 400, id="rainbow", light="pendant", target=None)
        self.error("/api/scenes/target", "bad-request", 400, id="rainbow", light="unknown", target={"source": "self"})
        self.assertEqual(self.post("/api/scenes/targets", id="rainbow", targets={"pendant": {"source": "self"}, "sky": {"source": "effect", "effect": "ha:" + "a" * 64}})[0], 200)
        self.assertEqual(self.post("/api/scenes/target", id="rainbow", light="sky", target=None)[0], 200)
        self.assertFalse(next(p for p in self.get()[1]["programs"] if p["id"] == "rainbow")["edited"])

    def test_favourite_choice_passive_and_captured_default(self):
        favs = self.get()[1]["favourites"]
        favs[0]["colour"] = {"ct": 500}
        before = list(self.adapter("sky").ha.calls)
        self.assertEqual(self.post("/api/favourites", light="sky", favourites=favs)[0], 200)
        self.assertEqual(self.post("/api/chosen", light="sky", chosen="1")[0], 200)
        self.assertEqual(self.adapter("sky").ha.calls, before)
        self.assertEqual(self.post("/api/stop", light="sky", look="default")[0], 200)
        call = self.adapter("sky").ha.calls[-1]
        self.assertEqual(call.fields["color_temp_kelvin"], 2000)
        self.assertEqual(call.fields["transition"], 2)

    def test_connection_binding_guard_and_no_auto_resume(self):
        a = self.adapter("strip")
        a._obs = replace(a._obs, ha_bound=False)
        self.error("/api/lights/connection", "ha-unbound", 400, light="strip", mode="home-assistant")
        self.error("/api/lights/connection", "ha-unbound", 400, light="strip", mode="direct", fallback=True)
        a._obs = replace(a._obs, ha_bound=True)
        self.assertEqual(self.post("/api/start", light="strip")[0], 200)
        code, status = self.post("/api/lights/connection", light="strip", mode="home-assistant")
        self.assertEqual(code, 200)
        light = next(l for l in status["lights"] if l["id"] == "strip")
        self.assertEqual(light["mode"], "home-assistant")
        self.assertFalse(light["playback"]["running"])
        self.assertEqual(light["layout"]["reason"], "home-assistant")

    def test_layout_overlay_fixed_coordinates_reset_and_conflicts(self):
        before = self.get("/api/lights/area/layout")[1]["layout"]
        code, _ = self.post("/api/lights/layout", light="area", base_revision=before["revision"], points=[dict(point="channel:0", x=.125, y=.875)], expect=0)
        self.assertEqual(code, 200)
        after = self.get("/api/lights/area/layout")[1]["layout"]
        p = next(p for p in after["path"]["points"] if p["id"] == "channel:0")
        self.assertEqual((p["x"], p["y"], p["placed"], p["device"]), (.125, .875, "owner", dict(x=0, y=1)))
        self.assertEqual(after["path"]["aspect"], before["path"]["aspect"])
        self.error("/api/lights/layout", "stale", 409, light="area", base_revision=before["revision"], reset=True)
        self.assertEqual(self.post("/api/lights/layout", light="area", base_revision=after["revision"], reset=True)[0], 200)
        self.assertEqual(self.get("/api/lights/area/layout")[1]["layout"]["revision"], before["revision"])
        self.error("/api/lights/layout", "unsupported", 400, light="strip", base_revision=before["revision"], reset=True)

    def test_house_partial_listed_noops_detach_and_stop(self):
        self.assertEqual(self.post("/api/scenes/target", id="rainbow", light="strip", target={"source": "self"})[0], 200)
        code, action = self.post("/api/house/start", program="rainbow", expect=1)
        self.assertEqual(code, 200)
        self.assertEqual([r["light"] for r in action["results"]], list(self.api.playbacks))
        self.assertEqual({m["light"] for m in action["status"]["members"]}, {"pendant", "strip"})
        listed = [r for r in action["results"] if r["light"].endswith("-listed")]
        self.assertTrue(all(r["outcome"] == "skipped" and r["reason"] == "listed-only" for r in listed))
        self.assertEqual(self.post("/api/start", light="strip")[0], 200)
        code, action = self.post("/api/house/stop", look="off")
        self.assertEqual(code, 200)
        self.assertTrue(self.api.playbacks["strip"]["running"])
        self.assertEqual(next(r for r in action["results"] if r["light"] == "strip")["reason"], "not-member")
        self.assertEqual(self.post("/api/house/stop", look="off")[0], 200)
        self.error("/api/house/stop", "bad-request", 400)

    def test_house_zero_accepted_409_preserves_run_and_stale_zero_commands(self):
        code, action = self.post("/api/house/start", program="rainbow")
        self.assertEqual(code, 200)
        run = action["status"]["run"]
        before = self.runtime.capture()
        self.error("/api/house/start", "stale", 409, program="rainbow", expect=1)
        self.assertEqual(self.runtime.capture(), before)
        self.adapter("pendant").fault(offline=True)
        code, action = self.post("/api/house/start", program="rainbow")
        self.assertEqual(code, 409)
        self.assertEqual(action["status"]["run"], run)
        self.assertNotIn("error", action)

    def test_participation_join_now_uncheck_then_and_failed_commit(self):
        self.post("/api/scenes/target", id="rainbow", light="strip", target={"source": "self"})
        self.post("/api/lights/participation", light="strip", enabled=False)
        self.post("/api/house/start", program="rainbow")
        initial = self.get("/api/house/status")[1]["run_library_revision"]
        self.runtime.clock.advance(12)
        self.assertEqual(self.post("/api/lights/participation", light="strip", enabled=True)[0], 200)
        self.assertTrue(self.api.playbacks["strip"]["running"])
        self.assertEqual(self.get("/api/house/status")[1]["run_library_revision"], initial)
        self.assertEqual(self.post("/api/lights/participation", light="strip", enabled=False)[0], 200)
        self.assertFalse(self.api.playbacks["strip"]["running"])
        self.assertEqual(self.adapter("strip").events[-1].operation, "colour")
        self.runtime.library.fault = "disk-before-replace"
        self.error("/api/lights/participation", "persistence-failed", 500, light="strip", enabled=True)
        self.assertFalse(self.api.playbacks["strip"]["running"])

    def test_hide_repairs_all_lights_and_house_without_look(self):
        self.post("/api/scenes/target", id="rainbow", light="strip", target={"source": "self"})
        self.post("/api/house/start", program="rainbow")
        before = self.runtime.capture()
        self.assertEqual(self.post("/api/scenes/hide", id="rainbow")[0], 200)
        self.assertFalse(self.api.playbacks["strip"]["running"])
        self.assertNotEqual(self.api.playbacks["strip"]["settings"]["program"], "rainbow")
        self.assertIsNone(self.get("/api/house/status")[1]["run"])
        self.assertEqual(self.runtime.capture(), before)

    def test_deadline_cached_path_and_fixed_safe_unexpected_error(self):
        r = request()
        r["received_at"] = -3
        self.assertEqual(self.api.handle(r), (503, {"error": "deadline-exceeded"}))
        self.adapter("area").pairing_start = lambda: (_ for _ in ()).throw(RuntimeError("synthetic private transport detail"))
        self.assertEqual(self.post("/api/pairing/start", light="area"), (500, {"error": "internal"}))
        self.adapter("area").pairing_start = lambda: (_ for _ in ()).throw(AdapterError("syncing"))
        self.assertEqual(self.post("/api/pairing/start", light="area"), (500, {"error": "internal"}))

    def test_maximum_reservation_and_serialization(self):
        maximum = self.api.status_size_reservation(lights=16)
        self.assertLessEqual(maximum, 131072)
        self.assertGreater(maximum, 110000)
        self.assertNotIn(b"e-", encode_response(dict(time=.0001, phase=0, name="\U0001f4a1")))
        self.assertNotIn(b"\\u", encode_response(dict(name="\U0001f4a1")))
        with self.assertRaises(AdapterError) as caught:
            encode_response({"value": "x" * 131072})
        self.assertEqual(caught.exception.word, "size-limit")

    def test_route_count_and_factory_four_place_rounding(self):
        self.assertEqual(len(POST_ROUTES), 21)
        p = next(p for p in self.get()[1]["programs"] if p["id"] == "nikolaus")
        self.assertEqual([c["position"] for c in p["colours"]], [0, .3333, .6667])
        for p in self.get()[1]["programs"]:
            for c in p["colours"]:
                if "position" in c:
                    self.assertLessEqual(len(str(c["position"]).partition(".")[2]), 4)

    def test_independent_effect_freezes_selected_phase_and_new_start_supersedes_intent(self):
        self.post("/api/start", light="strip")
        self.runtime.clock.advance(7)
        phase = self.api.phase("strip", self.runtime.clock())
        self.post("/api/effects/play", light="strip", effect="wled:0")
        self.assertEqual(self.api.take_intents(), [])
        self.runtime.clock.advance(10)
        self.assertEqual(self.api.phase("strip", self.runtime.clock()), phase)
        self.post("/api/start", light="strip")
        self.post("/api/start", light="strip")
        intents = self.api.take_intents()
        self.assertEqual(len(intents), 1)
        self.assertEqual(intents[0]["generation"], self.api.generations["strip"])
        self.assertEqual(intents[0]["recipe"]["id"], "rainbow")
        self.assertEqual(self.api.take_intents(), [])
        self.post("/api/stop", light="strip", look="off")
        self.assertEqual(self.api.take_intents(), [])

    def test_direct_authority_is_independent_from_selected_ha_authority(self):
        adapter = self.adapter("sky")
        adapter._obs = replace(adapter._obs, direct_paired=False, ha_authorized=True)
        sky = next(l for l in self.get()[1]["lights"] if l["id"] == "sky")
        self.assertTrue(sky["paired"])
        self.assertFalse(sky["connection"]["direct_paired"])
        self.assertTrue(sky["connection"]["ha_bound"])
        self.assertTrue(sky["connection"]["ha_available"])
        self.assertEqual(self.post("/api/start", light="sky")[0], 200)
        self.error("/api/lights/connection", "unsupported", 400, light="sky", mode="direct")

    def test_layout_oversize_is_typed_unavailable_and_disables_spatial(self):
        adapter = self.adapter("strip")
        layout = adapter.read_layout()
        adapter.read_layout = lambda **kwargs: replace(layout, geometry=dict(type="wled", oversized="x" * 131072))
        code, result = self.get("/api/lights/strip/layout")
        self.assertEqual(code, 200)
        self.assertEqual(result["layout"], dict(status="unavailable", observed_at=None, revision=None,
            reason="size-limit", geometry=None, path=None))
        strip = next(l for l in self.get()[1]["lights"] if l["id"] == "strip")
        self.assertFalse(strip["capabilities"]["spatial"])
        self.error("/api/start", "layout-size-limit", 400, light="strip")
        self.assertEqual(self.post("/api/effects/play", light="strip", effect="wled:0")[0], 200)

    def test_deadline_before_acceptance_has_no_late_start(self):
        adapter = self.adapter("strip")
        original = adapter.truth
        def delayed(**kwargs):
            self.runtime.clock.advance(3)
            return original(**kwargs)
        adapter.truth = delayed
        before = list(adapter.events)
        self.error("/api/start", "deadline-exceeded", 503, light="strip")
        self.assertFalse(self.api.playbacks["strip"]["running"])
        self.assertEqual(adapter.events, before)
        self.assertEqual(self.api.take_intents(), [])

    def test_expired_library_save_repairs_without_late_publication_or_id(self):
        save = self.runtime.library._save
        first = True
        def delayed(value, fault=None):
            nonlocal first
            save(value, fault)
            if first:
                first = False
                self.runtime.clock.advance(3)
        self.runtime.library._save = delayed
        self.error("/api/chosen", "persistence-failed", 500, chosen="5")
        self.assertEqual(self.runtime.library.view()["library_revision"], 0)
        self.assertEqual(self.get()[1]["chosen"], "4")
        self.assertEqual(json.loads((self.runtime.library.directory / "snapshot.json").read_text())["library_revision"], 0)

    def test_target_removal_detaches_after_commit_without_look(self):
        self.post("/api/scenes/target", id="rainbow", light="strip", target={"source": "self"})
        self.post("/api/house/start", program="rainbow")
        before = self.runtime.capture()
        self.runtime.library.fault = "disk-before-replace"
        self.error("/api/scenes/target", "persistence-failed", 500, id="rainbow", light="strip", target=None)
        self.assertTrue(self.api.playbacks["strip"]["running"])
        self.runtime.library.fault = None
        self.assertEqual(self.post("/api/scenes/target", id="rainbow", light="strip", target=None)[0], 200)
        self.assertFalse(self.api.playbacks["strip"]["running"])
        self.assertEqual(self.runtime.capture(), before)
        self.assertEqual(next(m for m in self.get("/api/house/status")[1]["members"] if m["light"] == "strip")["state"], "detached")

    def test_persisted_orphans_preserved_or_removed_and_house_ordered(self):
        self.runtime.library.state["scene_targets"]["rainbow"]["orphan"] = {"source": "self"}
        code, result = self.post("/api/house/start", program="rainbow")
        self.assertEqual(code, 200)
        self.assertEqual(result["results"][-1], dict(light="orphan", outcome="refused", reason="unsupported"))
        self.assertEqual(self.post("/api/house/start", program="rainbow", exclude=["orphan"])[1]["results"][-1], dict(light="orphan", outcome="skipped", reason="excluded"))
        self.error("/api/scenes/target", "bad-request", 400, id="rainbow", light="orphan", target={"source": "effect", "effect": "wled:0"})
        self.assertEqual(self.post("/api/scenes/target", id="rainbow", light="orphan", target=None)[0], 200)

    def test_operation_lru_evicts_all_lanes_together_and_revision_never_wraps(self):
        r = request("/api/settings", dict(contract_version=3), counter=100)
        self.assertEqual(self.api.handle(r)[0], 200)
        for i in range(32):
            client = format(i + 1, "016x")
            self.assertEqual(self.api.handle(request("/api/settings", dict(contract_version=3), client=client))[0], 200)
        self.assertEqual(self.api.handle(request("/api/settings", dict(contract_version=3), counter=1))[0], 200)
        self.assertEqual(len(self.api.operations.clients), 32)
        self.runtime.library.state["library_revision"] = MAX_REVISION
        self.error("/api/chosen", "bad-request", 400, chosen="4", expect=MAX_REVISION)
        self.assertEqual(self.runtime.library.state["library_revision"], MAX_REVISION)

    def test_response_byte_boundary_and_recipe_numeric_rules(self):
        self.assertEqual(len(encode_response({"x": "x" * (131072 - 8)})), 131072)
        with self.assertRaises(AdapterError):
            encode_response({"x": "x" * (131072 - 7)})
        recipe = dict(name="Reference", kind="moving", colours=[dict(hue=0, sat=100, position=0),
            dict(hue=120, sat=100, position=1)], tempo=48, bri=80, transition=100, plays="loop", direction="forward")
        self.error("/api/scenes/create", "bad-request", 400, scene=recipe)
        recipe["plays"] = "pingpong"
        code, result = self.post("/api/scenes/create", scene=recipe)
        self.assertEqual(code, 201)
        self.assertEqual(self.post("/api/settings", program=result["id"], plays="loop")[0], 200)

    def test_active_recipe_edit_queues_after_durability_preserving_timer_and_phase(self):
        self.post("/api/start", light="strip")
        self.api.take_intents()
        started = self.api.playbacks["strip"]["started_at"]
        self.runtime.clock.advance(7)
        phase = self.api.phase("strip", self.runtime.clock())
        recipe = dict(name="Reference", kind="still", colours=[{"ct": 370}, {"ct": 455}], tempo=None,
                      bri=30, transition=0, plays="loop", direction="forward")
        self.runtime.library.fault = "disk-after-replace"
        self.error("/api/scenes/override", "persistence-failed", 500, id="rainbow", scene=recipe)
        self.assertEqual(self.api.take_intents(), [])
        self.runtime.library.fault = None
        self.assertEqual(self.post("/api/scenes/override", id="rainbow", scene=recipe)[0], 200)
        intents = self.api.take_intents()
        self.assertEqual(len(intents), 1)
        self.assertEqual(intents[0]["recipe"]["kind"], "still")
        self.assertEqual(intents[0]["phase"], phase)
        self.assertEqual(self.api.playbacks["strip"]["started_at"], started)
        self.assertEqual(self.api.playbacks["strip"]["settings"]["brightness"], 80)
        self.assertEqual(self.api.playbacks["strip"]["settings"]["transition"], 100)
        self.assertEqual(self.post("/api/scenes/override", id="rainbow", scene=dict(recipe, name="Metadata"))[0], 200)
        self.assertEqual(self.api.take_intents(), [])

    def test_create_id_collision_retry_and_failed_create_never_returns_id(self):
        recipe = dict(name="Reference", kind="still", colours=[{"ct": 370}, {"ct": 455}], tempo=None,
                      bri=50, transition=0, plays="loop", direction="forward")
        first = self.post("/api/scenes/create", scene=recipe)[1]["id"]
        values = iter((first, "mine-ffffffffffffffff"))
        self.api.id_factory = lambda: next(values)
        self.assertEqual(self.post("/api/scenes/create", scene=recipe)[1]["id"], "mine-ffffffffffffffff")
        self.api.id_factory = lambda: "mine-aaaaaaaaaaaaaaaa"
        self.runtime.library.fault = "disk-directory-fsync"
        self.error("/api/scenes/create", "persistence-failed", 500, scene=recipe)
        self.assertNotIn("mine-aaaaaaaaaaaaaaaa", {p["id"] for p in self.get()[1]["programs"]})

    def test_participation_noop_does_not_restart_owned_member(self):
        self.post("/api/house/start", program="rainbow")
        generation = self.api.generations["pendant"]
        started = self.api.playbacks["pendant"]["started_at"]
        self.runtime.clock.advance(7)
        self.assertEqual(self.post("/api/lights/participation", light="pendant", enabled=True)[0], 200)
        self.assertEqual(self.api.generations["pendant"], generation)
        self.assertEqual(self.api.playbacks["pendant"]["started_at"], started)
        self.assertEqual(self.get()[1]["library_revision"], 1)

    def test_identical_override_is_still_edited_after_map_noop_until_root_reset(self):
        original = next(p for p in self.get()[1]["programs"] if p["id"] == "rainbow")
        recipe = {k: original[k] for k in ("kind", "colours", "tempo", "bri", "transition", "plays", "direction")}
        recipe["name"] = original["names"]["en"]
        self.assertEqual(self.post("/api/scenes/override", id="rainbow", scene=recipe)[0], 200)
        self.assertEqual(self.post("/api/scenes/target", id="rainbow", light="pendant", target={"source": "self"})[0], 200)
        self.assertTrue(next(p for p in self.get()[1]["programs"] if p["id"] == "rainbow")["edited"])
        self.assertEqual(self.post("/api/scenes/reset", id="rainbow")[0], 200)
        self.assertFalse(next(p for p in self.get()[1]["programs"] if p["id"] == "rainbow")["edited"])


if __name__ == "__main__":
    unittest.main()
