"""Pure v3 route and safety tests; no socket or real transport is constructed."""

from copy import deepcopy
from dataclasses import replace
import importlib.util
import json
import threading
from pathlib import Path
import unittest
from unittest.mock import patch

from service.api_v3 import (APIv3, AdapterError, CONTROL_ERRORS, MAX_REVISION, POST_ROUTES,
                            MemoryLibrary, encode_response, parse_body)
from service.adapters.base import DispatchContext, DispatchResult, Layout, Moment, revision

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


class NonCoalescingAdapter:
    """Reuse cached reads; every output call succeeds without queueing/fencing.

    No output reaches MemoryAdapter's admission or supersession machinery.
    This deliberately weak double isolates the controller's press ordering.
    """
    def __init__(self, cached, effect_frame):
        self.cached, self.effect_frame = cached, effect_frame
        self.calls = []

    def __getattr__(self, name):
        return getattr(self.cached, name)

    def cancel(self):
        return DispatchResult("accepted", cancelled=True)

    def clear_frame(self):
        return DispatchResult("accepted")

    def set_power(self, on, **kwargs):
        self.calls.append("default" if on else "off")
        return DispatchResult("accepted", cancelled=kwargs.get("stop", False))

    def play_effect(self, effect, settings, **kwargs):
        self.calls.append(effect)
        return DispatchResult("accepted", frame=deepcopy(self.effect_frame))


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

    def test_memory_library_and_house_share_the_bound_controller_lock(self):
        library = MemoryLibrary(self.api.factory)
        initial_lock = library.lock
        api = APIv3(self.runtime.registry, library, clock=self.runtime.clock)
        self.addCleanup(api.close)
        self.assertIsNot(library.lock, initial_lock)
        self.assertIs(library.lock, api.lock)
        self.assertIs(api.house.lock, api.lock)
        self.assertIsNot(library.serial, api.lock)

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
            self.assertEqual(set(light["capabilities"]), {"on_off", "colour", "effects", "spatial",
                                                        "brightness", "pairing", "transport"})
            self.assertIs(type(light["capabilities"]["brightness"]), bool)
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
        self.runtime.control(dict(action="fault", light="sky", kind="owner-key-provisioned"))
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
            self.runtime._refresh(light.adapter, "health")
        self.error("/api/start", "cache-stale", 503, light="strip")
        self.error("/api/effects/play", "cache-stale", 503, light="strip", effect="wled:0")
        self.assertEqual(self.post("/api/stop", light="strip", look="off")[0], 200)
        self.runtime._refresh(self.adapter("strip"), "layout")
        self.assertEqual(self.post("/api/start", light="strip")[0], 200)
        self.adapter("strip").read_layout = lambda **kwargs: Layout("unavailable", reason="size-limit")
        self.error("/api/start", "layout-size-limit", 400, light="strip")
        self.assertEqual(self.post("/api/stop", light="strip", look="off")[0], 200)

    def test_unknown_current_and_stale_current_allow_fresh_list_effect(self):
        adapter = self.adapter("strip")
        adapter._effects = replace(adapter._effects, unknown_current=True)
        self.assertEqual(self.post("/api/effects/play", light="strip", effect="wled:0")[0], 200)
        self.runtime.clock.advance(31)
        self.runtime._refresh(adapter, "health")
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
        self.runtime.control(dict(action="fault", light="sky", kind="ha-sky-bound"))
        self.assertEqual(self.post("/api/lights/connection", light="sky", mode="home-assistant")[0], 200)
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
        # Durable library acceptance queues its look; the engine drains it.
        self.api.take_intents()
        self.assertEqual(self.adapter("strip").events[-1].operation, "colour")
        self.runtime.library.fault = "disk-before-replace"
        self.error("/api/lights/participation", "persistence-failed", 500, light="strip", enabled=True)
        self.assertFalse(self.api.playbacks["strip"]["running"])

    def test_post_reply_keeps_commit_status_after_later_engine_dispatch(self):
        self.post("/api/scenes/target", id="rainbow", light="panels", target={"source": "self"})
        self.assertEqual(self.post("/api/house/start", program="rainbow")[0], 200)
        effect = self.adapter("panels").read_effects().items[0].id
        code, reply = self.post("/api/scenes/target", id="rainbow", light="panels",
                                target={"source": "effect", "effect": effect})
        self.assertEqual(code, 200)
        panels = next(light for light in reply["lights"] if light["id"] == "panels")
        self.assertIsNone(panels["playback"]["now"]["sent"])
        self.assertTrue(any(intent.light == "panels" for intent in self.api.house.intents))
        committed = encode_response(reply)
        self.runtime.drain_intents()
        self.assertEqual(encode_response(reply), committed)
        status = self.get()[1]
        current = next(light for light in status["lights"] if light["id"] == "panels")
        self.assertEqual(current["playback"]["now"]["sent"]["effect"]["id"], effect)
        self.assertEqual(status["library_revision"], reply["library_revision"])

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
        self.runtime.control(dict(action="fault", light="sky", kind="ha-sky-bound"))
        self.assertEqual(self.post("/api/lights/connection", light="sky", mode="home-assistant")[0], 200)
        adapter = self.adapter("sky")
        adapter._obs = replace(adapter._obs, direct_paired=False, ha_authorized=True)
        sky = next(l for l in self.get()[1]["lights"] if l["id"] == "sky")
        self.assertTrue(sky["paired"])
        self.assertFalse(sky["connection"]["direct_paired"])
        self.assertTrue(sky["connection"]["ha_bound"])
        self.assertTrue(sky["connection"]["ha_available"])
        self.assertEqual(self.post("/api/start", light="sky")[0], 200)
        self.assertEqual(self.post("/api/lights/connection", light="sky", mode="direct")[0], 200)
        self.error("/api/start", "needs-secret", 503, light="sky")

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

    def test_fractional_time_sweep_all_surfaces_and_frame_hashes(self):
        from decimal import Decimal
        def times(value, key=None):
            if isinstance(value, dict):
                for k, v in value.items():
                    times(v, k)
            elif isinstance(value, list):
                for v in value:
                    times(v)
            elif key in {"server_time", "checked_at", "observed_at", "started_at", "ends_at", "at"} and value is not None:
                self.assertGreaterEqual(Decimal(str(value)).as_tuple().exponent, -4, (key, value))
        for seconds in (.1, .1, .1, .3333, .0001, 9.3655, 290.1, .0002):
            self.runtime.advance(seconds)
            self.assertEqual(self.post("/api/effects/play", light="strip", effect="wled:0")[0], 200)
            self.post("/api/settings", light="strip", duration=1)
            for path in ("/api/status", "/api/house/status", "/api/lights/strip/frame", "/api/lights/strip/effects", "/api/lights/pendant/layout"):
                code, value = self.get(path)
                self.assertEqual(code, 200)
                times(value)
                wire = json.loads(encode_response(value), parse_float=Decimal)
                times(wire)
            frame = self.get("/api/lights/strip/frame")[1]["frame"]
            digest = frame["sent"].pop("frame")
            self.assertEqual(digest, revision(frame))
        value = json.loads(encode_response({"at": 1000.00005, "checked_at": 1000.00015}))
        self.assertEqual(value, {"at": 1000, "checked_at": 1000.0002})

    def test_public_status_start_and_duration_invariant_for_reader(self):
        # The reader rejects the entire status if one playback violates this
        # bound. Exercise decimal ties through GET and wire encoding, rather
        # than comparing the controller's unrounded internal timestamps.
        def invariant(playback):
            self.assertEqual(playback["started_at"] is not None, playback["running"])
            duration = playback.get("settings", {}).get("duration")
            if playback["running"] and duration:
                self.assertIsNotNone(playback.get("ends_at"))
                self.assertLessEqual(abs(playback["ends_at"] - playback["started_at"] - duration * 60), .00011)
            else:
                self.assertIsNone(playback.get("ends_at"))

        for wall in (1800704628.49265, 1800704628.49255, 1800704628.12345, 1800704628.12346):
            for duration in (1, 1440, 0):
                with self.subTest(wall=wall, duration=duration):
                    runtime = fake.Runtime()
                    self.addCleanup(runtime.close)
                    self.addCleanup(runtime.api.close)
                    runtime.clock.wall = wall
                    counter = 0

                    def post(path, **value):
                        nonlocal counter
                        counter += 1
                        code, reply = runtime.api.handle(request(path, dict(contract_version=3, **value), counter=counter))
                        self.assertEqual(code, 200, reply)
                        return reply

                    def get(path="/api/status"):
                        code, reply = runtime.api.handle(request(path))
                        self.assertEqual(code, 200, reply)
                        return json.loads(encode_response(reply))

                    def status(stage):
                        reply = get()
                        with self.subTest(stage=stage, surface="alias"):
                            invariant(reply)
                        for light in reply["lights"]:
                            with self.subTest(stage=stage, light=light["id"]):
                                invariant(light["playback"])
                        return {light["id"]: light["playback"] for light in reply["lights"]}

                    self.assertFalse(status("idle")["pendant"]["running"])
                    invariant(get("/api/house/status"))
                    post("/api/scenes/target", id="rainbow", light="strip", target={"source": "self"})
                    for light in ("pendant", "strip"):
                        post("/api/settings", light=light, duration=duration)
                    post("/api/house/start", program="rainbow")
                    members = status("house start")
                    house = get("/api/house/status")
                    invariant(house)  # HouseStatus has no duration or ends_at.
                    self.assertTrue(house["running"])
                    self.assertEqual({member["light"] for member in house["members"]}, {"pendant", "strip"})
                    for light in ("pendant", "strip"):
                        self.assertTrue(members[light]["running"])
                        self.assertEqual(members[light]["settings"]["duration"], duration)
                        self.assertEqual(members[light]["started_at"], house["started_at"])
                    post("/api/house/stop", look="off")
                    stopped = status("house stop")
                    self.assertTrue(all(not stopped[light]["running"] for light in ("pendant", "strip")))

                    post("/api/start", light="pendant")
                    started = status("individual start")["pendant"]
                    self.assertTrue(started["running"])
                    self.assertEqual(started["settings"]["duration"], duration)
                    runtime.clock.advance(7)
                    # Ensure a real edit for every case, including duration=0.
                    post("/api/settings", light="pendant", duration=2)
                    edited = status("running duration changed to 2")["pendant"]
                    self.assertTrue(edited["running"])
                    self.assertEqual(edited["settings"]["duration"], 2)
                    self.assertEqual(edited["started_at"], started["started_at"])
                    post("/api/settings", light="pendant", duration=duration)
                    edited = status("running duration edit")["pendant"]
                    self.assertTrue(edited["running"])
                    self.assertEqual(edited["settings"]["duration"], duration)
                    self.assertEqual(edited["started_at"], started["started_at"])
                    post("/api/stop", light="pendant", look="off")
                    self.assertFalse(status("individual stop")["pendant"]["running"])

    def test_refused_effect_begin_preserves_runtime_and_house_for_every_word(self):
        self.post("/api/scenes/target", id="rainbow", light="strip", target={"source": "effect", "effect": "wled:0"})
        self.post("/api/house/start", program="rainbow")
        self.runtime.clock.advance(.1)
        def snapshot():
            return deepcopy((self.api.playbacks, self.api.phase_at, self.api.generations,
                             self.api.intents, self.api.house.status(), self.adapter("strip").read_frame()))
        for route in ("/api/effects/play", "/api/start"):
            for word in sorted(CONTROL_ERRORS):
                with self.subTest(route=route, word=word):
                    before, capture = snapshot(), self.runtime.capture()
                    with patch.object(self.adapter("strip"), "play_effect", side_effect=AdapterError(word)):
                        code, value = self.post(route, light="strip", **({"effect": "wled:0"} if route.endswith("play") else {}))
                    expected = word if self.api._error_allowed(route, "POST", word) else "internal"
                    self.assertEqual((code, value), (AdapterError(expected).status, {"error": expected}))
                    self.assertEqual(snapshot(), before)
                    self.assertEqual(self.runtime.capture(), capture)

    def test_effect_freshness_refuses_before_adapter_dispatch(self):
        adapter = self.adapter("strip")
        self.runtime.clock.advance(901)
        self.runtime._refresh(adapter, "health")
        self.runtime._refresh(adapter, "current")
        with patch.object(adapter, "play_effect", wraps=adapter.play_effect) as dispatch:
            self.error("/api/effects/play", "cache-stale", 503, light="strip", effect="wled:0")
        dispatch.assert_not_called()

    def test_mapped_effect_sent_keeps_scene_and_canonical_hash(self):
        self.post("/api/scenes/target", id="rainbow", light="strip", target={"source": "effect", "effect": "wled:0"})
        self.assertEqual(self.post("/api/start", light="strip")[0], 200)
        frame = self.get("/api/lights/strip/frame")[1]["frame"]
        self.assertEqual(frame["sent"]["program"], "rainbow")
        self.assertEqual(frame["sent"]["effect"]["id"], "wled:0")
        self.assertEqual(self.api.playbacks["strip"]["playing"], "scene")
        digest = frame["sent"].pop("frame")
        self.assertEqual(digest, revision(frame))

    def test_connection_noop_and_fallback_save_only_preferences(self):
        self.post("/api/scenes/target", id="rainbow", light="strip", target={"source": "self"})
        self.post("/api/house/start", program="rainbow")
        adapter = self.adapter("strip")
        def snapshot():
            house = self.api.house.status()
            house.pop("library_revision")  # each preference commit advances this envelope
            return deepcopy((self.api.playbacks, self.api.generations, self.api.intents, house))
        before = snapshot()
        layout, effects, capture = adapter.read_layout(), adapter.read_effects(), self.runtime.capture()
        for fallback in (False, True, True):
            previous_revision = self.get()[1]["library_revision"]
            self.assertEqual(self.post("/api/lights/connection", light="strip", mode="direct", fallback=fallback)[0], 200)
            light = next(l for l in self.get()[1]["lights"] if l["id"] == "strip")
            self.assertEqual(light["connection"]["fallback"], fallback)
            self.assertEqual(self.get()[1]["library_revision"], previous_revision + 1)
            self.assertEqual(self.api.house.status()["library_revision"], previous_revision + 1)
            self.assertEqual(snapshot(), before)
            self.assertEqual((adapter.read_layout(), adapter.read_effects(), self.runtime.capture()), (layout, effects, capture))
        self.assertEqual(set(self.runtime.library.state["light_states"]["strip"]), {"mode", "fallback"})

    def test_connection_change_drains_without_look_and_retains_direct_cache(self):
        adapter = self.adapter("strip")
        layout = adapter.read_layout()
        self.post("/api/start", light="strip")
        capture = self.runtime.capture()
        with patch.object(adapter, "configure_connection", wraps=adapter.configure_connection) as configure:
            self.assertEqual(self.post("/api/lights/connection", light="strip", mode="home-assistant")[0], 200)
            configure.assert_called_once_with(mode="home-assistant", fallback=False)
        self.assertFalse(self.api.playbacks["strip"]["running"])
        self.assertEqual(self.api.playbacks["strip"]["last_end"]["look"], "none")
        self.assertEqual(self.runtime.capture(), capture)
        self.assertEqual(self.post("/api/lights/connection", light="strip", mode="direct")[0], 200)
        self.assertEqual(adapter.read_layout(), layout)
        self.assertEqual(self.post("/api/start", light="strip")[0], 200)

    def test_participation_join_preflight_refusal_preserves_commit_and_run(self):
        self.post("/api/scenes/target", id="rainbow", light="strip", target={"source": "self"})
        self.post("/api/lights/participation", light="strip", enabled=False)
        self.post("/api/house/start", program="rainbow")
        adapter = self.adapter("strip")
        adapter._layout = replace(adapter._layout, failed=True)
        before = deepcopy((self.runtime.library.state, self.api.playbacks, self.api.house.status()))
        self.error("/api/lights/participation", "cache-stale", 503, light="strip", enabled=True)
        self.assertEqual((self.runtime.library.state, self.api.playbacks, self.api.house.status()), before)

    def test_participation_uncheck_preflight_precedes_commit_and_end(self):
        self.post("/api/house/start", program="rainbow")
        self.adapter("pendant").fault(external_sync=True)
        before = deepcopy((self.runtime.library.state, self.api.playbacks, self.api.house.status()))
        capture = self.runtime.capture()
        self.error("/api/lights/participation", "syncing", 409, light="pendant", enabled=False)
        self.assertEqual((self.runtime.library.state, self.api.playbacks, self.api.house.status()), before)
        self.assertEqual(self.runtime.capture(), capture)

    def test_candidate_catalogue_is_revalidated_before_any_persistence(self):
        self.runtime.library.state["programs"][0]["bri"] = 0
        before = deepcopy(self.runtime.library.state)
        self.error("/api/chosen", "bad-request", 400, chosen="5")
        self.assertEqual(self.runtime.library.state, before)
        self.assertEqual(self.runtime.library.writes, [])

    def test_target_patch_reserves_complete_replacement_representation(self):
        # A serializer seam models an oversized retained map. The current
        # 16-target grammar fits below this independent defence-in-depth bound.
        original = encode_response
        def encoded(value):
            if isinstance(value, dict) and value.keys() == {"contract_version", "expect", "id", "targets"}:
                return b"x" * 16385
            return original(value)
        before = deepcopy(self.runtime.library.state)
        with patch("service.api_v3.encode_response", side_effect=encoded):
            self.error("/api/scenes/target", "size-limit", 400, id="rainbow", light="strip", target={"source": "self"})
        self.assertEqual(self.runtime.library.state, before)
        self.assertEqual(self.runtime.library.writes, [])

    def test_hide_and_delete_clear_sent_for_previously_selected_scene(self):
        scene = dict(name="Reference", kind="still", colours=[{"ct": 370}, {"ct": 455}], tempo=None,
                     bri=50, transition=0, plays="loop", direction="forward")
        own = self.post("/api/scenes/create", scene=scene)[1]["id"]
        for sid, action in (("rainbow", "hide"), (own, "delete")):
            self.post("/api/scenes/target", id=sid, light="strip", target={"source": "effect", "effect": "wled:0"})
            self.post("/api/settings", light="strip", program=sid)
            self.post("/api/start", light="strip")
            self.post("/api/settings", light="strip", program="read")
            self.assertEqual(self.api.playbacks["strip"]["now"]["sent"]["program"], sid)
            capture = self.runtime.capture()
            self.assertEqual(self.post("/api/scenes/" + action, id=sid)[0], 200)
            self.assertIsNone(self.api.playbacks["strip"]["now"]["sent"])
            self.assertIsNone(self.get("/api/lights/strip/frame")[1]["frame"])
            self.assertEqual(self.runtime.capture(), capture)

    def test_house_exclude_duplicate_and_unknown_refuse_without_new_run(self):
        self.post("/api/house/start", program="rainbow")
        before = deepcopy((self.api.playbacks, self.api.house.status()))
        for excluded in (["strip", "strip"], ["unknown"]):
            self.error("/api/house/start", "bad-request", 400, program="rainbow", exclude=excluded)
            self.assertEqual((self.api.playbacks, self.api.house.status()), before)

    def test_layout_points_xor_reset_refuses_before_commit(self):
        base = self.get("/api/lights/area/layout")[1]["layout"]["revision"]
        for fields in ({}, dict(points=[], reset=True)):
            self.error("/api/lights/layout", "bad-request", 400, light="area", base_revision=base, **fields)
        self.assertEqual(self.runtime.library.writes, [])

    def test_legacy_stop_requires_exact_look_only_shape(self):
        self.post("/api/start")
        before = deepcopy(self.api.playbacks)
        for counter, extra in enumerate((dict(light="pendant"), dict(unexpected=True)), 100):
            self.assertEqual(self.api.handle(request("/api/stop", dict(look="off", **extra), counter=counter)), (400, {"error": "bad-request"}))
            self.assertEqual(self.api.playbacks, before)

    def test_transport_wait_does_not_hold_snapshot_lock_or_publish_over_stop(self):
        entered, release = threading.Event(), threading.Event()
        result = []
        adapter = self.adapter("strip")
        frame = adapter.play_effect("wled:0", self.api.play_settings("strip"), context=self.api.context("strip"))
        def delayed(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("test transport barrier stalled")
            return frame
        with patch.object(adapter, "play_effect", side_effect=delayed):
            worker = threading.Thread(target=lambda: result.append(self.post("/api/effects/play", light="strip", effect="wled:0")))
            worker.start()
            try:
                self.assertTrue(entered.wait(5))
                # Acquiring proves the transport released the read lock; the
                # timeout aborts a deadlock, never establishes expected latency.
                self.assertTrue(self.api.lock.acquire(timeout=5))
                try:
                    self.assertEqual(self.get()[0], 200)
                    self.api.clear("strip", self.runtime.clock())
                finally:
                    self.api.lock.release()
            finally:
                release.set()
                worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result, [(503, {"error": "deadline-exceeded"})])
        self.assertFalse(self.api.playbacks["strip"]["running"])

    def test_ambiguous_dispatch_cancels_only_its_owned_light_until_reconciled(self):
        self.post("/api/scenes/target", id="rainbow", light="strip", target={"source": "self"})
        self.post("/api/house/start", program="rainbow")
        other = deepcopy(self.api.playbacks["pendant"])
        adapter = self.adapter("strip")
        adapter.queue_dispatch("uncertain")
        self.error("/api/effects/play", "ambiguous-command", 503, light="strip", effect="wled:0")
        self.assertFalse(self.api.playbacks["strip"]["running"])
        self.assertEqual(self.api.playbacks["strip"]["last_end"]["reason"], "user")
        self.assertEqual(self.api.playbacks["pendant"], other)
        member = next(m for m in self.api.house.status()["members"] if m["light"] == "strip")
        self.assertEqual((member["state"], member["reason"]), ("failed", "ambiguous-command"))
        self.error("/api/start", "ambiguous-command", 503, light="strip")
        self.runtime._refresh(adapter, "health")
        self.assertTrue(adapter.observe().ambiguous)
        self.runtime._refresh(adapter, "current")
        self.assertFalse(adapter.observe().ambiguous)
        self.assertFalse(self.api.playbacks["strip"]["running"])
        self.assertEqual(self.post("/api/start", light="strip")[0], 200)
        adapter.fault(ambiguous=True)
        epoch = adapter.snapshot().quarantine.epoch
        self.error("/api/stop", "ambiguous-command", 503, light="strip", look="default")
        self.error("/api/stop", "ambiguous-command", 503, light="strip", look="off")
        self.assertEqual(adapter.snapshot().quarantine.epoch, epoch)
        result = adapter.reconcile(epoch=epoch, context=self.api.context("strip"))
        self.assertIsNone(result.error)
        self.assertFalse(adapter.observe().ambiguous)

    def test_uncertain_dispatch_preserves_truth_precedence_and_quarantine(self):
        for word, code, fault in (("syncing", 409, dict(external_sync=True)),
                                  ("sync-unknown", 503, dict(guard_known=False))):
            with self.subTest(word=word):
                runtime = fake.Runtime()
                self.addCleanup(runtime.close)
                api = runtime.api
                adapter = runtime.registry.get("strip").adapter
                self.assertEqual(api.handle(request("/api/start", dict(contract_version=3, light="strip")))[0], 200)
                play_effect = adapter.play_effect
                results = []

                def raced(*args, **kwargs):
                    # The reference records real synthetic uncertainty first;
                    # the double supplies ownership/guard truth at completion.
                    result = play_effect(*args, **kwargs)
                    adapter.fault(**fault)
                    results.append(replace(result, error=word))
                    return results[-1]

                adapter.queue_dispatch("uncertain", components=("accepted", "uncertain", "not-sent"))
                with patch.object(adapter, "play_effect", side_effect=raced):
                    self.assertEqual(api.handle(request("/api/effects/play",
                        dict(contract_version=3, light="strip", effect="wled:0"), counter=2)),
                        (code, {"error": word}))
                snapshot = adapter.snapshot()
                self.assertTrue(results[0].cancelled)
                self.assertEqual(snapshot.quarantine.epoch, results[0].quarantine_epoch)
                self.assertEqual(results[0].components, ("accepted", "uncertain", "not-sent"))
                self.assertTrue(snapshot.quarantine.outputs)
                self.assertTrue(snapshot.quarantine.dispatches)
                self.assertEqual(snapshot.dispatches[-1].outcome, "uncertain")
                self.assertIsNone(adapter.read_frame()["frame"])
                self.assertFalse(api.playbacks["strip"]["running"])
                before = runtime.capture()
                self.assertEqual(api.handle(request("/api/start",
                    dict(contract_version=3, light="strip"), counter=3)), (code, {"error": word}))
                self.assertEqual(adapter.snapshot().quarantine, snapshot.quarantine)
                self.assertEqual(runtime.capture(), before)

    def test_settings_change_updates_house_ownership_and_user_end_reason(self):
        self.post("/api/house/start", program="rainbow")
        self.post("/api/settings", program="read")
        member = self.api.house.status()["members"][0]
        self.assertEqual((member["state"], member["reason"]), ("detached", "user"))
        self.post("/api/house/start", program="rainbow")
        self.adapter("pendant").fault(external_sync=True)
        self.post("/api/settings", brightness=50)
        self.assertFalse(self.api.playbacks["pendant"]["running"])
        self.assertEqual(self.api.playbacks["pendant"]["last_end"]["reason"], "user")
        self.assertEqual(self.api.house.status()["members"][0]["state"], "detached")

    def test_hue_ha_route_observes_effect_intersection(self):
        self.post("/api/lights/connection", light="area", mode="home-assistant")
        self.runtime.advance(300)
        effects = self.get("/api/lights/area/effects")[1]["effects"]
        self.assertEqual(effects["status"], "ready")
        self.assertTrue(effects["items"])
        self.assertTrue(all(i["id"].startswith("ha:") for i in effects["items"]))
        self.assertEqual(self.post("/api/effects/play", light="area", effect=effects["items"][0]["id"])[0], 200)

    def test_concurrent_settings_cannot_be_overwritten_by_effect_completion(self):
        entered, release = threading.Event(), threading.Event()
        adapter, result = self.adapter("strip"), []
        frame = adapter.play_effect("wled:0", self.api.play_settings("strip"), context=self.api.context("strip"))
        def delayed(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("test transport barrier stalled")
            return frame
        with patch.object(adapter, "play_effect", side_effect=delayed):
            worker = threading.Thread(target=lambda: result.append(self.post("/api/effects/play", light="strip", effect="wled:0")))
            worker.start()
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.post("/api/settings", light="strip", brightness=37)[0], 200)
            finally:
                release.set()
                worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result[0][0], 200)
        self.assertEqual(self.api.playbacks["strip"]["settings"]["brightness"], 37)
        self.assertTrue(self.api.playbacks["strip"]["running"])
        self.assertEqual(self.adapter("strip")._native_current, "Reference")

    def test_every_refused_look_unwraps_the_v2_error(self):
        for look in ("default", "off"):
            for word in ("ambiguous-command", "syncing", "deadline-exceeded"):
                with self.subTest(look=look, word=word):
                    before = self.runtime.capture()
                    result = DispatchResult("not-sent", cancelled=True, error=word)
                    with patch.object(self.adapter("strip"), "set_power", return_value=result):
                        self.error("/api/stop", word, AdapterError(word).status, light="strip", look=look)
                    self.assertFalse(self.api.playbacks["strip"]["running"])
                    self.assertEqual(self.runtime.capture(), before)

    def test_real_house_start_stop_opt_out_and_single_generation_owner(self):
        from service.house import House
        self.assertIsInstance(self.api.house, House)
        for light in ("area", "strip", "panels", "panels-listed", "strip-listed"):
            self.post("/api/scenes/target", id="rainbow", light=light, target={"source": "self"})
        self.post("/api/lights/participation", light="panels", enabled=False)
        code, reply = self.post("/api/house/start", program="rainbow")
        self.assertEqual(code, 200)
        results = {r["light"]: (r["outcome"], r["reason"]) for r in reply["results"]}
        self.assertEqual(results["panels"], ("skipped", "opt-out"))
        for light in ("panels-listed", "strip-listed"):
            self.assertEqual(results[light], ("skipped", "listed-only"))
            self.assertFalse(any(e.operation != "read" for e in self.adapter(light).events))
        for light in ("pendant", "area", "strip"):
            self.assertEqual(results[light], ("accepted", None))
            self.assertEqual(self.api.house.playbacks[light].generation, self.api.generations[light])
        self.post("/api/settings", light="strip", end="off")
        self.assertEqual(self.post("/api/lights/participation", light="strip", enabled=False)[0], 200)
        member = next(m for m in self.api.house.status()["members"] if m["light"] == "strip")
        self.assertEqual((member["state"], member["reason"]), ("detached", "opt-out"))
        self.api.take_intents()
        self.assertEqual(self.adapter("strip").events[-1].operation, "off")
        code, reply = self.post("/api/house/stop", look="off")
        self.assertEqual(code, 200)
        self.assertFalse(reply["status"]["running"])
        self.assertEqual(next(r for r in reply["results"] if r["light"] == "strip")["reason"], "not-member")

    def test_house_layout_write_replans_current_phase_and_timer(self):
        self.post("/api/scenes/target", id="rainbow", light="area", target={"source": "self"})
        self.post("/api/house/start", program="rainbow")
        before = deepcopy(self.api.playbacks["area"])
        generation, run = self.api.generations["area"], self.api.house.run
        base = self.get("/api/lights/area/layout")[1]["layout"]["revision"]
        self.assertEqual(self.post("/api/lights/layout", light="area", base_revision=base,
            points=[dict(point="channel:1", x=.25, y=.25)])[0], 200)
        layout = self.get("/api/lights/area/layout")[1]["layout"]
        self.assertNotEqual(base, layout["revision"])
        self.assertEqual(self.api.generations["area"], generation + 1)
        self.assertEqual(self.api.house.run, run)
        self.assertEqual(self.api.playbacks["area"]["started_at"], before["started_at"])
        self.assertEqual(self.api.playbacks["area"]["ends_at"], before["ends_at"])
        intent = next(i for i in self.api.take_intents() if i["light"] == "area")
        self.assertEqual(intent["layout_revision"], layout["revision"])
        self.assertEqual(intent["generation"], self.api.generations["area"])

    def test_invalid_layout_and_orientation_refuse_spatial_house_members(self):
        self.runtime.library.state["layout_overlays"]["area"] = dict(base_geometry="f" * 64, points=[])
        self.runtime.control(dict(action="fault", light="panels", kind="orientation-unconfirmed"))
        for light, reason in (("area", "invalid-layout"), ("panels", "orientation-unconfirmed")):
            self.post("/api/scenes/target", id="rainbow", light=light, target={"source": "self"})
            self.assertEqual(self.get(f"/api/lights/{light}/layout")[1]["layout"]["reason"], reason)
            self.error("/api/start", "unsupported", 400, light=light)
            entry = next(e for e in self.get()[1]["lights"] if e["id"] == light)
            self.assertFalse(entry["capabilities"]["spatial"])
        code, reply = self.post("/api/house/start", program="rainbow")
        self.assertEqual(code, 200)
        for light in ("area", "panels"):
            result = next(r for r in reply["results"] if r["light"] == light)
            self.assertEqual((result["outcome"], result["reason"]), ("refused", "unsupported"))

    def test_connection_refusal_precedes_durable_commit(self):
        before = deepcopy((self.runtime.library.state, self.api.playbacks, self.api.generations))
        self.error("/api/lights/connection", "ha-unbound", 400, light="sky", mode="home-assistant")
        self.assertEqual((self.runtime.library.state, self.api.playbacks, self.api.generations), before)
        self.assertEqual(self.runtime.library.writes, [])
        adapter = self.adapter("strip")
        adapter._obs = replace(adapter._obs, ha_bound=False)
        self.error("/api/lights/connection", "ha-unbound", 400, light="strip", mode="direct", fallback=True)
        self.assertEqual(self.runtime.library.writes, [])

    def test_stop_waits_for_inflight_write_then_device_and_status_agree(self):
        self.post("/api/lights/connection", light="strip", mode="home-assistant")
        self.runtime.advance(300)
        adapter = self.adapter("strip")
        effect = adapter.read_effects().items[0].id
        entered, release, cancelled = threading.Event(), threading.Event(), threading.Event()
        results = {}
        original_call, original_cancel = adapter.ha.call, adapter._cancel_local
        def held(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            return original_call(*args, **kwargs)
        def cancel():
            original_cancel()
            cancelled.set()
        with patch.object(adapter.ha, "call", side_effect=held), patch.object(adapter, "_cancel_local", side_effect=cancel):
            playing = threading.Thread(target=lambda: results.update(play=self.api.handle(request(
                "/api/effects/play", dict(contract_version=3, light="strip", effect=effect), client="aaaaaaaaaaaaaaaa"))))
            playing.start()
            self.assertTrue(entered.wait(5))
            stopping = threading.Thread(target=lambda: results.update(stop=self.api.handle(request(
                "/api/stop", dict(contract_version=3, light="strip", look="off"), client="bbbbbbbbbbbbbbbb"))))
            stopping.start()
            try:
                self.assertTrue(cancelled.wait(5))
                self.assertEqual(self.get()[0], 200)
            finally:
                release.set()
                playing.join(5)
                stopping.join(5)
        self.assertFalse(playing.is_alive() or stopping.is_alive())
        self.assertEqual(results["play"], (503, {"error": "deadline-exceeded"}))
        self.assertEqual(results["stop"][0], 200)
        self.assertFalse(self.api.playbacks["strip"]["running"])
        self.assertFalse(adapter._actual_state["on"])
        self.assertEqual([e.operation for e in adapter.events if e.operation != "read"], ["effect", "off"])

    def test_concurrent_house_starts_publish_in_dispatch_order(self):
        self.post("/api/scenes/target", id="rainbow", light="strip", target={"source": "effect", "effect": "wled:0"})
        self.post("/api/scenes/target", id="read", light="strip", target={"source": "self"})
        entered, release, queued = threading.Event(), threading.Event(), threading.Event()
        original_play, original_consume = self.adapter("strip").play_effect, self.api.operations.consume
        results = {}
        def held(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            return original_play(*args, **kwargs)
        def consume(operation, lane):
            original_consume(operation, lane)
            if operation and operation[0] == "bbbbbbbbbbbbbbbb":
                queued.set()
        def start(program, client):
            results[program] = self.api.handle(request("/api/house/start",
                dict(contract_version=3, program=program), client=client))
        with patch.object(self.adapter("strip"), "play_effect", side_effect=held), patch.object(self.api.operations, "consume", side_effect=consume):
            first = threading.Thread(target=start, args=("rainbow", "aaaaaaaaaaaaaaaa"))
            second = threading.Thread(target=start, args=("read", "bbbbbbbbbbbbbbbb"))
            first.start()
            self.assertTrue(entered.wait(5))
            second.start()
            try:
                self.assertTrue(queued.wait(5))
            finally:
                release.set()
                first.join(5)
                second.join(5)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual([results[p][0] for p in ("rainbow", "read")], [200, 200])
        self.assertNotEqual(results["rainbow"][1]["status"]["run"], results["read"][1]["status"]["run"])
        self.assertEqual(self.api.house.status()["program"], "read")
        self.assertEqual(self.api.playbacks["strip"]["settings"]["program"], "read")
        self.assertEqual(self.api.generations["strip"], self.api.house.playbacks["strip"].generation)

    def test_controller_coalesces_obsolete_effect_waiters(self):
        adapter = self.adapter("strip")
        entered, release = threading.Event(), threading.Event()
        original = adapter._before_write
        results, workers = {}, []
        def held(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            return original(*args, **kwargs)
        def press(name, client):
            results[name] = self.api.handle(request("/api/effects/play",
                dict(contract_version=3, light="strip", effect="wled:0"), client=client))
        owner = adapter.config.credential_owner
        with patch.object(adapter, "_before_write", side_effect=held):
            try:
                for index, name in enumerate(("active", "obsolete", "latest"), 1):
                    worker = threading.Thread(target=press, args=(name, format(index, "016x")))
                    workers.append(worker)
                    worker.start()
                    if index == 1:
                        self.assertTrue(entered.wait(5))
                    else:
                        with self.api.waiter_changed:
                            self.assertTrue(self.api.waiter_changed.wait_for(
                                lambda: self.api.controller_waiters[owner]["output"] >= index, timeout=5))
                        if index == 2:
                            for effect in ("malformed", "wled:999"):
                                self.assertEqual(self.api.handle(request("/api/effects/play",
                                    dict(contract_version=3, light="strip", effect=effect), client="ffffffffffffffff",
                                    counter=1 if effect == "malformed" else 2)), (400, {"error": "bad-request"}))
                            self.assertEqual(self.api.waiter_sequence, 2)
            finally:
                release.set()
                for worker in workers:
                    worker.join(5)
        self.assertFalse(any(worker.is_alive() for worker in workers))
        self.assertEqual(results["obsolete"], (503, {"error": "deadline-exceeded"}))
        self.assertEqual([results[name][0] for name in ("active", "latest")], [200, 200])
        self.assertEqual([e.operation for e in adapter.events if e.operation != "read"], ["effect", "effect"])

    def test_controller_latest_look_precedes_newer_queued_effect(self):
        # Obtain a valid fixed receipt before installing the non-coalescing
        # double. None of the concurrent presses below reaches memory output.
        self.assertEqual(self.post("/api/effects/play", light="strip", effect="wled:0")[0], 200)
        cached = self.adapter("strip")
        adapter = NonCoalescingAdapter(cached, cached.read_frame()["frame"])
        entry = self.runtime.registry.get("strip")
        self.runtime.registry._lights["strip"] = replace(entry, adapter=adapter)
        owner = adapter.config.credential_owner
        permit = self.api.controller_permits[owner]
        sequence = self.api.waiter_sequence
        permit.acquire()
        results, workers = {}, []
        def press(name, path, value, client):
            results[name] = self.api.handle(request(path, dict(contract_version=3, light="strip", **value), client=client))
        try:
            for index, (name, path, value) in enumerate((
                    ("old-look", "/api/stop", dict(look="off")),
                    ("latest-look", "/api/stop", dict(look="default")),
                    ("effect", "/api/effects/play", dict(effect="wled:0"))), 1):
                worker = threading.Thread(target=press, args=(name, path, value, format(index, "016x")))
                workers.append(worker)
                worker.start()
                with self.api.waiter_changed:
                    self.assertTrue(self.api.waiter_changed.wait_for(
                        lambda: self.api.controller_waiters.get(owner, {}).get("output", 0) >= sequence + index, timeout=5))
        finally:
            permit.release()
            for worker in workers:
                worker.join(5)
        self.assertFalse(any(worker.is_alive() for worker in workers))
        self.assertEqual(results["old-look"], (503, {"error": "deadline-exceeded"}))
        self.assertEqual([results[name][0] for name in ("latest-look", "effect")], [200, 200])
        self.assertEqual(adapter.calls, ["default", "wled:0"])

    def test_slow_controller_does_not_block_other_light_or_library(self):
        entered, release = threading.Event(), threading.Event()
        adapter = self.adapter("strip")
        original = adapter._before_write
        results = {}
        def held(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(8))
            return original(*args, **kwargs)
        with patch.object(adapter, "_before_write", side_effect=held):
            worker = threading.Thread(target=lambda: results.update(slow=self.api.handle(request(
                "/api/effects/play", dict(contract_version=3, light="strip", effect="wled:0"), client="aaaaaaaaaaaaaaaa"))))
            worker.start()
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.post("/api/start", light="area")[0], 200)
                self.assertEqual(self.post("/api/chosen", chosen="5")[0], 200)
                self.assertFalse(release.is_set())
                self.assertTrue(worker.is_alive())
                self.assertTrue(self.api.playbacks["area"]["running"])
                self.assertEqual(self.runtime.library.view()["light_states"]["pendant"]["chosen"], "5")
            finally:
                release.set()
                worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(results["slow"][0], 200)
        self.assertTrue(self.api.playbacks["area"]["running"])

    def test_house_excluded_controller_does_not_serialize_other_members(self):
        owner = self.adapter("strip").config.credential_owner
        self.post("/api/scenes/target", id="rainbow", light="strip", target={"source": "self"})
        self.api.controller_permits[owner].acquire()
        try:
            code, reply = self.post("/api/house/start", program="rainbow", exclude=["strip"])
        finally:
            self.api.controller_permits[owner].release()
        self.assertEqual(code, 200)
        self.assertEqual(next(r for r in reply["results"] if r["light"] == "strip")["reason"], "excluded")

    def test_library_refuses_before_staging_when_state_lock_misses_deadline(self):
        before = self.runtime.library.view()
        entered, release = threading.Event(), threading.Event()
        def hold():
            with self.api.lock:
                entered.set()
                release.wait(5)
        worker = threading.Thread(target=hold)
        worker.start()
        try:
            self.assertTrue(entered.wait(5))
            value = request("/api/chosen", dict(contract_version=3, chosen="5"))
            value["received_at"] = -2.95
            self.assertEqual(self.api.handle(value), (500, {"error": "persistence-failed"}))
            self.assertEqual(self.runtime.library.view(), before)
            self.assertEqual(self.runtime.library.writes, [])
        finally:
            release.set()
            worker.join(5)
        self.assertEqual(self.runtime.library.view(), before)
        self.assertEqual(self.api.handle(request("/api/chosen", dict(contract_version=3, chosen="5"))), (409, {"error": "stale"}))

    def test_expired_library_request_is_definite_persistence_refusal(self):
        value = request("/api/chosen", dict(contract_version=3, chosen="5"))
        value["received_at"] = -3
        self.assertEqual(self.api.handle(value), (500, {"error": "persistence-failed"}))
        self.assertEqual(self.runtime.library.writes, [])
        self.assertEqual(self.runtime.library.view()["library_revision"], 0)

    def test_library_participation_queues_look_without_device_io(self):
        self.post("/api/scenes/target", id="rainbow", light="strip", target={"source": "self"})
        self.post("/api/house/start", program="rainbow")
        with patch.object(self.adapter("strip"), "set_power", side_effect=AssertionError("library dispatched device I/O")):
            self.assertEqual(self.post("/api/lights/participation", light="strip", enabled=False)[0], 200)
        self.assertFalse(self.api.playbacks["strip"]["running"])
        self.assertTrue(any(i.light == "strip" and i.operation == "look" for i in self.api.house.intents))
        self.api.take_intents()
        self.assertEqual(self.adapter("strip").events[-1].operation, "colour")

    def test_independent_failed_playback_has_user_end_reason(self):
        self.assertEqual(self.post("/api/start", light="strip")[0], 200)
        self.assertFalse(self.api.house._owned("strip"))
        self.runtime.control(dict(action="fault", light="strip", kind="timeout-after-write"))
        p = self.api.playbacks["strip"]
        self.assertFalse(p["running"])
        self.assertEqual(p["last_end"], dict(at=self.runtime.clock().wall, reason="user", look="none"))

    def test_house_generation_setter_cancels_adapter_generation_and_frame(self):
        self.runtime.colour_fixture("strip")
        adapter = self.adapter("strip")
        previous = adapter.snapshot().generation
        self.assertIsNotNone(adapter.read_frame()["frame"])
        with self.api.lock:
            self.api.house.playbacks["strip"].generation += 1
        self.assertGreater(adapter.snapshot().generation, previous)
        self.assertIsNone(adapter.read_frame()["frame"])
        self.assertNotIn("strip", self.api.intents)

    def test_house_replan_generation_checks_frame_invalidation_refusal(self):
        self.assertEqual(self.post("/api/scenes/target", id="rainbow", light="strip", target={"source": "self"})[0], 200)
        self.assertEqual(self.post("/api/house/start", program="rainbow")[0], 200)
        refusal = DispatchResult("not-sent", error="device-unreachable")
        with patch.object(self.adapter("strip"), "cancel", return_value=refusal) as cancel:
            with self.api.lock, self.assertRaises(AdapterError) as caught:
                self.api.house.playbacks["strip"].replan_generation()
        cancel.assert_called_once_with()
        self.assertEqual(caught.exception.word, "device-unreachable")
        self.assertNotIn("strip", self.api.intents)

    def test_house_intent_collection_checks_frame_invalidation_refusal(self):
        self.assertEqual(self.post("/api/scenes/target", id="rainbow", light="strip", target={"source": "self"})[0], 200)
        refusal = DispatchResult("not-sent", error="device-unreachable")
        with patch.object(self.adapter("strip"), "clear_frame", return_value=refusal) as clear:
            code, reply = self.post("/api/house/start", program="rainbow")
        clear.assert_called_once_with()
        self.assertEqual(code, 200)  # pendant accepted; strip reports its own refusal
        result = next(row for row in reply["results"] if row["light"] == "strip")
        self.assertEqual((result["outcome"], result["reason"]), ("refused", "device-unreachable"))
        self.assertFalse(self.api.playbacks["strip"]["running"])
        self.assertNotIn("strip", self.api.intents)

    def test_recipe_route_checks_frame_invalidation_refusal_during_plan(self):
        self.assertEqual(self.post("/api/start", light="strip")[0], 200)
        recipe = dict(name="Reference", kind="still", colours=[{"ct": 370}, {"ct": 455}], tempo=None,
                      bri=30, transition=0, plays="loop", direction="forward")
        before = deepcopy(self.runtime.library.state)
        playback = deepcopy(self.api.playbacks["strip"])
        # Library planning has a passive adapter facade. Refuse there so the
        # later transaction replay cannot mask an unchecked planning call.
        with patch("service.api_v3._PlanAdapter.frame_handoff",
                   return_value=DispatchResult("not-sent", error="internal")) as handoff:
            self.error("/api/scenes/override", "internal", 500, id="rainbow", scene=recipe)
        handoff.assert_called_once_with(cancel=False)
        self.assertEqual(self.runtime.library.state, before)
        self.assertEqual(self.api.playbacks["strip"], playback)

    def test_layout_route_checks_frame_invalidation_refusal_during_plan(self):
        self.assertEqual(self.post("/api/start", light="area")[0], 200)
        base = self.get("/api/lights/area/layout")[1]["layout"]["revision"]
        before = deepcopy(self.runtime.library.state)
        playback = deepcopy(self.api.playbacks["area"])
        with patch("service.api_v3._PlanAdapter.frame_handoff",
                   return_value=DispatchResult("not-sent", error="internal")) as handoff:
            self.error("/api/lights/layout", "internal", 500, light="area", base_revision=base,
                       points=[dict(point="channel:1", x=.25, y=.25)])
        handoff.assert_called_once_with(cancel=True)
        self.assertEqual(self.runtime.library.state, before)
        self.assertEqual(self.api.playbacks["area"], playback)

    def test_successful_stop_does_not_invoke_failure_path(self):
        self.post("/api/start", light="strip")
        with patch.object(self.api, "fail_playback", side_effect=AssertionError("successful stop failed")):
            self.assertEqual(self.post("/api/stop", light="strip", look="off")[0], 200)
        self.assertEqual(self.api.playbacks["strip"]["last_end"]["look"], "off")


if __name__ == "__main__":
    unittest.main()
