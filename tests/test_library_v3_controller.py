"""Controller/durable-writer races, using only guarded in-memory devices."""

from copy import deepcopy
from dataclasses import replace
from itertools import count
import threading
import time
import unittest
from unittest import mock

from service.api_v3 import APIv3, MemoryLibrary
from service import library_v3 as lib
import test_api_v3 as boundary
import test_library_v3 as fixture


class ControllerTests(fixture.Base):
    def setUp(self):
        super().setUp()
        self.fake = None
        self.counter = 0
        self.addCleanup(self.close)
        self.restart()

    def close(self):
        if self.fake is not None:
            if hasattr(self.api, "close"):
                self.api.close()
            fixture.settle(self.library)
            self.fake.close()
            self.fake = None

    def restart(self, *, background=False, configure=None):
        self.close()
        self.fake = boundary.fake.Runtime()
        self.startup_capture = self.fake.capture()
        if configure:
            configure(self.fake)
        self.store = lib.SnapshotStore(self.directory)
        self.library = lib.Library(self.store, boundary.fake.factory_catalogue,
            configs=[entry.config.adapter for entry in self.fake.registry],
            clock=lambda: self.fake.clock().wall, log=self.logs.append)
        self.library.maintenance_enabled = background
        identifiers = count(1)
        self.api = APIv3(self.fake.registry, self.library, clock=self.fake.clock,
            layouts=lib.Layouts(), id_factory=lambda: "mine-" + format(next(identifiers), "016x"),
            read_guard=lambda light, *, at: getattr(self.fake.registry.get(light).adapter, "guard_observation", None))

    def get(self, path="/api/status"):
        return self.api.handle(boundary.request(path))

    def post(self, path, **value):
        self.counter += 1
        if path not in ("/api/settings", "/api/start", "/api/stop", "/api/house/stop",
                        "/api/effects/play", "/api/pairing/start"):
            value.setdefault("expect", self.library.view()["library_revision"])
        return self.api.handle(boundary.request(path, dict(contract_version=3, **value), counter=self.counter))

    def start(self, callback):
        result, done = [], threading.Event()
        def run():
            try:
                result.append(callback())
            except BaseException as error:
                result.append(error)
            finally:
                done.set()
        thread = threading.Thread(target=run)
        thread.start()
        self.addCleanup(lambda: thread.join(4))
        return result, done, thread

    def hold(self, stage="after-file-fsync"):
        entered, release = threading.Event(), threading.Event()
        used = []
        def checkpoint(point):
            if point == stage and not used:
                used.append(True)
                entered.set()
                if not release.wait(4):
                    raise OSError("test barrier expired")
        self.store.checkpoint = checkpoint
        self.addCleanup(release.set)
        return entered, release

    def state(self):
        with self.api.lock:
            return deepcopy((self.api.playbacks, self.api.phase_at, self.api.generations,
                self.api.intents, self.api.house.run, self.api.house.program, self.api.house.members,
                self.api.house.intents, self.fake.capture(),
                {entry.config.adapter.light: (entry.adapter.config, entry.adapter.snapshot(),
                                             entry.adapter._frame) for entry in self.api.registry}))

    def test_committed_status_targets_and_house_reads_complete_during_disk_io(self):
        entered, release = self.hold("before-directory-fsync")
        result, done, writer = self.start(lambda: self.post("/api/scenes/hide", id="rainbow"))
        self.assertTrue(entered.wait(2))
        reads, read_done, reader = self.start(lambda: [self.get(path) for path in
            ("/api/status", "/api/scenes/rainbow/targets", "/api/house/status")])
        try:
            self.assertTrue(read_done.wait(.5), "controller reads blocked behind library disk I/O")
            status, targets, house = reads[0]
            self.assertEqual([status[0], targets[0], house[0]], [200, 200, 200])
            for response in (status[1], targets[1], house[1]):
                self.assertEqual(response["library_revision"], 0)
                self.assertTrue(response["library_pending"])
            self.assertTrue(any(p["id"] == "rainbow" for p in status[1]["programs"]))
            self.assertEqual(status[1]["settings"]["program"], "rainbow")
            self.assertFalse(done.is_set())
        finally:
            release.set()
            writer.join(4)
            reader.join(4)
        self.assertEqual(result[0][0], 200)
        self.assertFalse(result[0][1]["library_pending"])
        self.assertNotEqual(self.disk()["settings"]["program"], "rainbow")

    def test_settings_and_foreign_end_rebase_during_hide_without_reviving(self):
        self.assertEqual(self.post("/api/start", light="strip")[0], 200)
        entered, release = self.hold()
        result, _, writer = self.start(lambda: self.post("/api/scenes/hide", id="rainbow"))
        self.assertTrue(entered.wait(2))
        settings, done, slider = self.start(lambda: self.post("/api/settings", light="strip", brightness=23, round=97))
        try:
            self.assertTrue(done.wait(.5), "settings blocked behind disk I/O")
            self.assertEqual(settings[0][0], 200)
            with self.api.lock:
                self.api.clear("strip", self.fake.clock(), "foreign")
            end = deepcopy(self.api.playbacks["strip"]["last_end"])
        finally:
            release.set()
            writer.join(4)
            slider.join(4)
        self.assertEqual(result[0][0], 200)
        playback = self.api.playbacks["strip"]
        self.assertFalse(playback["running"])
        self.assertEqual(playback["last_end"], end)
        self.assertEqual(playback["settings"]["brightness"], 23)
        self.assertEqual(playback["settings"]["round"], 97)
        self.assertEqual(self.disk()["light_states"]["strip"]["settings"], playback["settings"])
        self.assertEqual(self.disk()["light_states"]["strip"]["last_end"], end)

    def test_new_independent_selection_and_timer_survive_disk_rebase(self):
        self.assertEqual(self.post("/api/start", light="strip")[0], 200)
        entered, release = self.hold()
        result, _, writer = self.start(lambda: self.post("/api/scenes/hide", id="rainbow"))
        self.assertTrue(entered.wait(2))
        try:
            other = next(p["id"] for p in self.library.view()["programs"] if p["id"] != "rainbow")
            self.assertEqual(self.post("/api/settings", light="strip", program=other)[0], 200)
            with self.api.lock:
                self.api.clear("strip", self.fake.clock(), "timer", "off")
        finally:
            release.set()
            writer.join(4)
        self.assertEqual(result[0][0], 200)
        saved = self.disk()["light_states"]["strip"]
        self.assertEqual(saved["settings"]["program"], other)
        self.assertEqual(saved["last_end"]["reason"], "timer")
        self.assertEqual(saved["last_end"]["look"], "off")
        self.assertFalse(self.api.playbacks["strip"]["running"])

    def test_persistence_failure_applies_no_runtime_house_connection_or_frame_effect(self):
        self.assertEqual(self.post("/api/scenes/target", id="rainbow", light="strip", target={"source": "self"})[0], 200)
        self.assertEqual(self.post("/api/house/start", program="rainbow")[0], 200)
        adapter = self.api.registry.get("strip").adapter
        engine = self.fake.api
        self.fake.api = self.api
        try:
            self.fake.colour_fixture("strip")
        finally:
            self.fake.api = engine
        self.assertIsNotNone(adapter.read_frame()["frame"])
        cases = [
            ("/api/scenes/hide", dict(id="rainbow")),
            ("/api/lights/connection", dict(light="strip", mode="home-assistant")),
            ("/api/lights/participation", dict(light="strip", enabled=False)),
            ("/api/scenes/target", dict(id="rainbow", light="strip", target=None)),
        ]
        for path, value in cases:
            for point in ("before-file-fsync", "after-replace", "before-directory-fsync"):
                with self.subTest(path=path, point=point):
                    before, view = self.state(), self.library.view()
                    failed = []
                    def fail(stage):
                        if stage == point and not failed:
                            failed.append(True)
                            raise OSError()
                    self.store.checkpoint = fail
                    self.assertEqual(self.post(path, **value), (500, {"error": "persistence-failed"}))
                    fixture.settle(self.library)
                    self.assertEqual(self.state(), before)
                    self.assertEqual(self.library.view(), view)
                    replay = boundary.request(path, dict(contract_version=3, expect=view["library_revision"], **value),
                                              counter=self.counter)
                    self.assertEqual(self.api.handle(replay), (409, {"error": "stale"}))
        self.store.checkpoint = lambda _: None

    def test_connection_and_opt_out_end_are_in_the_acknowledged_snapshot(self):
        self.assertEqual(self.post("/api/start", light="strip")[0], 200)
        self.assertEqual(self.post("/api/lights/connection", light="strip", mode="home-assistant")[0], 200)
        saved = self.disk()["light_states"]["strip"]
        self.assertEqual(saved["mode"], "home-assistant")
        self.assertEqual(saved["last_end"], self.api.playbacks["strip"]["last_end"])
        self.assertIsNotNone(saved["last_end"])
        self.assertFalse(self.api.playbacks["strip"]["running"])
        self.assertEqual(self.post("/api/scenes/target", id="rainbow", light="strip", target={"source": "self"})[0], 200)
        self.assertEqual(self.post("/api/house/start", program="rainbow")[0], 200)
        self.assertEqual(self.post("/api/lights/participation", light="strip", enabled=False)[0], 200)
        saved = self.disk()["light_states"]["strip"]
        self.assertFalse(saved["house_enabled"])
        self.assertEqual(saved["last_end"], self.api.playbacks["strip"]["last_end"])
        self.assertEqual(self.api.house.members["strip"][1], "opt-out")

    def test_participation_join_persists_loaded_recipe_settings(self):
        self.assertEqual(self.post("/api/scenes/target", id="rainbow", light="strip", target={"source": "self"})[0], 200)
        self.assertEqual(self.post("/api/lights/participation", light="strip", enabled=False)[0], 200)
        self.assertEqual(self.post("/api/settings", light="strip", brightness=17, round=79)[0], 200)
        self.assertEqual(self.post("/api/house/start", program="rainbow")[0], 200)
        self.assertEqual(self.post("/api/lights/participation", light="strip", enabled=True)[0], 200)
        self.assertTrue(self.api.playbacks["strip"]["running"])
        settings = self.api.playbacks["strip"]["settings"]
        self.assertNotEqual(settings["brightness"], 17)
        self.assertEqual(self.disk()["light_states"]["strip"]["settings"], settings)

    def test_house_stop_during_join_save_cannot_be_revived_at_publication(self):
        self.assertEqual(self.post("/api/scenes/target", id="rainbow", light="strip", target={"source": "self"})[0], 200)
        self.assertEqual(self.post("/api/lights/participation", light="strip", enabled=False)[0], 200)
        self.assertEqual(self.post("/api/house/start", program="rainbow")[0], 200)
        entered, release = self.hold()
        result, _, writer = self.start(lambda: self.post("/api/lights/participation", light="strip", enabled=True))
        self.assertTrue(entered.wait(2))
        stopped, stop_done, stopper = self.start(lambda: self.post("/api/house/stop", look="off"))
        try:
            self.assertTrue(stop_done.wait(.5), "house stop blocked behind library disk I/O")
            self.assertEqual(stopped[0][0], 200)
        finally:
            release.set()
            writer.join(4)
            stopper.join(4)
        self.assertEqual(result[0][0], 200)
        self.assertTrue(self.disk()["light_states"]["strip"]["house_enabled"])
        self.assertTrue(all(not p["running"] for p in self.api.playbacks.values()))
        self.assertFalse(any(intent.operation == "start" and intent.light == "strip"
                             for intent in self.api.house.intents))

    def test_restart_restores_settings_end_and_preferences_without_runtime_activity(self):
        self.assertEqual(self.post("/api/settings", light="strip", brightness=29, round=103, end="off")[0], 200)
        self.assertEqual(self.post("/api/start", light="strip")[0], 200)
        with self.api.lock:
            self.api.clear("strip", self.fake.clock(), "timer", "off")
        self.assertEqual(self.post("/api/settings", brightness=42, offset=123)[0], 200)
        self.assertEqual(self.post("/api/chosen", light="strip", chosen="6")[0], 200)
        self.assertEqual(self.post("/api/lights/participation", light="area", enabled=False)[0], 200)
        self.assertEqual(self.post("/api/lights/connection", light="strip", mode="home-assistant", fallback=True)[0], 200)
        self.assertEqual(self.post("/api/start", light="pendant")[0], 200)
        # A plain library acknowledgement captures the independent latest run's
        # settings/end, while none of its active runtime is serialized.
        self.assertEqual(self.post("/api/chosen", chosen="5")[0], 200)
        disk = self.disk()
        before_bytes = (self.directory / "settings.json").read_bytes()
        self.restart()
        self.assertEqual((self.directory / "settings.json").read_bytes(), before_bytes)
        status = self.get()[1]
        self.assertEqual(status["settings"], disk["settings"])
        strip = next(e for e in status["lights"] if e["id"] == "strip")
        for key in ("settings", "last_end", "favourites", "chosen"):
            self.assertEqual(strip["playback"][key], disk["light_states"]["strip"][key])
        self.assertEqual(strip["mode"], "home-assistant")
        self.assertTrue(strip["connection"]["fallback"])
        self.assertFalse(next(e for e in status["lights"] if e["id"] == "area")["house_enabled"])
        self.assertEqual(status["chosen"], "5")
        self.assertTrue(all(not e["playback"]["running"] and e["playback"]["now"]["sent"] is None
                            for e in status["lights"]))
        self.assertIsNone(self.get("/api/house/status")[1]["run"])
        self.assertEqual(self.fake.capture(), self.startup_capture)

    def test_automatic_background_save_persists_settings_and_end_without_revision_change(self):
        self.restart(background=True)
        saved = threading.Event()
        self.store.checkpoint = lambda stage: saved.set() if stage == "after-directory-fsync" else None
        self.assertEqual(self.post("/api/settings", brightness=24)[0], 200)
        with self.api.lock:
            self.api.clear("strip", self.fake.clock(), "foreign")
        self.assertTrue(saved.wait(2), "no automatic settings/end save")
        self.api.close()
        fixture.settle(self.library)
        disk = self.disk()
        self.assertEqual(disk["library_revision"], 0)
        self.assertEqual(disk["settings"]["brightness"], 24)
        self.assertEqual(disk["light_states"]["strip"]["last_end"]["reason"], "foreign")

    def test_restore_refused_ha_preferences_preserves_store_and_other_lights(self):
        from test_adapter_ha_shared import fixture as ha_fixture
        for cause in ("binding", "profile", "user", "journal"):
            with self.subTest(cause=cause):
                self.restart()
                self.assertEqual(self.post("/api/lights/connection", light="strip",
                    mode="home-assistant", fallback=True)[0], 200)
                raw = (self.directory / "settings.json").read_bytes()
                other_lights = [e for e in self.get()[1]["lights"] if e["id"] != "strip"]
                adapters = []
                def configure(runtime):
                    adapter, client, _, _ = ha_fixture()
                    adapter.config = replace(adapter.config, light="strip")
                    if cause == "binding":
                        client.binding = replace(client.binding, entities=("light.other_reference",))
                    elif cause == "profile":
                        client.binding = replace(client.binding, profile=None)
                    elif cause == "user":
                        client.dedicated_user = "other_reference_user"
                    else:
                        client.recovery.failed = True
                    entry = runtime.registry.get("strip")
                    runtime.registry._lights["strip"] = replace(entry, adapter=adapter,
                        config=replace(entry.config, adapter=adapter.config))
                    adapters.append(adapter)
                self.restart(configure=configure)
                adapter = adapters[0]
                self.assertEqual((self.directory / "settings.json").read_bytes(), raw)
                self.assertTrue(self.library.runtime()["strip"]["fallback"])
                self.assertFalse(adapter.config.fallback)
                status = self.get()[1]
                self.assertEqual([e for e in status["lights"] if e["id"] != "strip"], other_lights)
                strip = next(e for e in status["lights"] if e["id"] == "strip")
                self.assertEqual(strip["connection"]["blocked"], "ha-unbound")
                self.assertIsNone(strip["connection"]["active"])
                self.assertEqual(strip["mode"], "home-assistant")
                self.assertFalse(strip["playback"]["running"])
                self.assertEqual(self.post("/api/start", light="strip"), (400, {"error": "ha-unbound"}))
                self.assertEqual(self.post("/api/start", light="pendant")[0], 200)
                self.assertIn("lightycon: saved connection preference refused", self.logs)
                # A later healthy configuration accepts the unchanged preference.
                self.restart()
                self.assertTrue(self.api.registry.get("strip").adapter.config.fallback)
                self.assertEqual(self.api.registry.get("strip").adapter.config.mode, "home-assistant")

    def test_restore_refused_mode_or_fallback_never_rewrites_preference(self):
        for mode, fallback in (("home-assistant", False), ("direct", True)):
            with self.subTest(mode=mode, fallback=fallback):
                self.restart()
                self.assertEqual(self.post("/api/lights/connection", light="strip", mode=mode, fallback=fallback)[0], 200)
                raw = (self.directory / "settings.json").read_bytes()
                def unbind(runtime):
                    adapter = runtime.registry.get("strip").adapter
                    adapter._obs = replace(adapter._obs, ha_bound=False)
                self.restart(configure=unbind)
                self.assertEqual((self.directory / "settings.json").read_bytes(), raw)
                prefs = self.library.runtime()["strip"]
                self.assertEqual((prefs["mode"], prefs["fallback"]), (mode, fallback))
                adapter = self.api.registry.get("strip").adapter
                self.assertEqual((adapter.config.mode, adapter.config.fallback), ("direct", False))
                strip = next(e for e in self.get()[1]["lights"] if e["id"] == "strip")
                before = self.fake.capture()
                if mode == "home-assistant":
                    self.assertEqual(strip["mode"], "home-assistant")
                    self.assertEqual(strip["state"], "unsupported")
                    self.assertEqual(strip["connection"]["blocked"], "ha-unbound")
                    self.assertIsNone(strip["connection"]["active"])
                    self.assertFalse(strip["paired"])
                    self.assertFalse(strip["reachable"])
                    self.assertEqual(self.post("/api/start", light="strip"), (400, {"error": "ha-unbound"}))
                    self.assertEqual(self.fake.capture(), before)
                else:
                    # A refused fallback alone keeps the healthy direct route (§11 A7).
                    self.assertEqual(strip["mode"], "direct")
                    self.assertEqual(strip["state"], "ready")
                    self.assertIsNone(strip["connection"]["blocked"])
                    self.assertEqual(strip["connection"]["active"], "direct")
                    self.assertEqual(self.post("/api/start", light="strip")[0], 200)
                self.assertEqual(self.post("/api/start", light="pendant")[0], 200)

    def test_refused_fallback_status_projects_applied_preferences_together(self):
        self.assertEqual(self.post("/api/lights/connection", light="strip", mode="direct", fallback=True)[0], 200)
        def unbind(runtime):
            adapter = runtime.registry.get("strip").adapter
            adapter._obs = replace(adapter._obs, ha_bound=False)
        self.restart(configure=unbind)
        strip = next(e for e in self.get()[1]["lights"] if e["id"] == "strip")
        applied = self.api.registry.get("strip").adapter.config
        self.assertEqual((strip["mode"], strip["connection"]["fallback"]), (applied.mode, applied.fallback))
        self.assertEqual((strip["mode"], strip["connection"]["fallback"]), ("direct", False))
        self.assertTrue(self.library.runtime()["strip"]["fallback"])

    def test_refused_ha_selection_blocks_all_output_until_committed_connection_write(self):
        self.assertEqual(self.post("/api/scenes/target", id="rainbow", light="strip", target={"source": "self"})[0], 200)
        self.assertEqual(self.post("/api/lights/connection", light="strip", mode="home-assistant")[0], 200)
        def unbind(runtime):
            adapter = runtime.registry.get("strip").adapter
            adapter._obs = replace(adapter._obs, ha_bound=False)
        self.restart(configure=unbind)
        adapter = self.api.registry.get("strip").adapter
        before = self.fake.capture()
        for path, value in (("/api/start", {}), ("/api/stop", {"look": "off"}),
                ("/api/effects/play", {"effect": "wled:0"}), ("/api/pairing/start", {})):
            with self.subTest(path=path):
                self.assertEqual(self.post(path, light="strip", **value), (400, {"error": "ha-unbound"}))
                self.assertEqual(self.fake.capture(), before)
        reply = self.post("/api/house/start", program="rainbow")[1]
        result = next(r for r in reply["results"] if r["light"] == "strip")
        self.assertEqual((result["outcome"], result["reason"]), ("refused", "ha-unbound"))
        self.assertNotIn("strip", self.api.intents)
        self.assertFalse(self.api.playbacks["strip"]["running"])
        self.assertEqual([e for e in self.fake.capture()["events"] if e["light"] == "strip"],
                         [e for e in before["events"] if e["light"] == "strip"])
        # A recovered observation alone cannot revive the rejected selection.
        adapter._obs = replace(adapter._obs, ha_bound=True)
        self.assertEqual(self.post("/api/chosen", light="strip", chosen="5")[0], 200)
        self.assertEqual(self.post("/api/start", light="strip"), (400, {"error": "ha-unbound"}))
        def fail(stage):
            if stage == "before-file-fsync":
                raise OSError("synthetic persistence failure")
        self.store.checkpoint = fail
        self.assertEqual(self.post("/api/lights/connection", light="strip", mode="direct"),
                         (500, {"error": "persistence-failed"}))
        self.assertEqual(self.post("/api/start", light="strip"), (400, {"error": "ha-unbound"}))
        self.store.checkpoint = lambda _: None
        self.assertTrue(self.api.maintain())
        self.assertEqual(self.post("/api/lights/connection", light="strip", mode="home-assistant")[0], 200)
        self.assertFalse(self.api.playbacks["strip"]["running"])
        self.assertEqual(self.post("/api/start", light="strip")[0], 200)
        self.assertEqual(self.api.intents["strip"]["route"], "home-assistant")

    def test_refused_ha_selection_preserves_ordered_safety_and_healthy_restart(self):
        self.assertEqual(self.post("/api/lights/connection", light="strip", mode="home-assistant")[0], 200)
        def unbind(runtime):
            adapter = runtime.registry.get("strip").adapter
            adapter._obs = replace(adapter._obs, ha_bound=False)
        self.restart(configure=unbind)
        adapter = self.api.registry.get("strip").adapter
        unbound = adapter.observe()
        before = self.fake.capture()
        for fault, word, code in (({"external_sync": True}, "syncing", 409),
                ({"guard_known": False}, "sync-unknown", 503), ({"ambiguous": True}, "ambiguous-command", 503)):
            with self.subTest(word=word), mock.patch.object(adapter, "observe", return_value=replace(unbound, **fault)):
                strip = next(e for e in self.get()[1]["lights"] if e["id"] == "strip")
                self.assertEqual(strip["mode"], "home-assistant")
                self.assertEqual(strip["connection"]["blocked"], word)
                self.assertEqual(self.post("/api/start", light="strip"), (code, {"error": word}))
                self.assertEqual(self.fake.capture(), before)
        self.restart()
        strip = next(e for e in self.get()[1]["lights"] if e["id"] == "strip")
        self.assertEqual((strip["mode"], strip["connection"]["active"]), ("home-assistant", "home-assistant"))
        self.assertFalse(strip["playback"]["running"])
        self.assertEqual(self.post("/api/start", light="strip")[0], 200)

    def test_refused_ha_selection_accepts_explicit_direct_without_ha_rebinding(self):
        self.assertEqual(self.post("/api/lights/connection", light="strip", mode="home-assistant")[0], 200)
        def unbind(runtime):
            adapter = runtime.registry.get("strip").adapter
            adapter._obs = replace(adapter._obs, ha_bound=False)
        self.restart(configure=unbind)
        self.assertEqual(self.post("/api/start", light="strip"), (400, {"error": "ha-unbound"}))
        code, status = self.post("/api/lights/connection", light="strip", mode="direct")
        self.assertEqual(code, 200)
        strip = next(e for e in status["lights"] if e["id"] == "strip")
        self.assertEqual((strip["mode"], strip["connection"]["active"]), ("direct", "direct"))
        self.assertIsNone(strip["connection"]["blocked"])
        self.assertFalse(strip["connection"]["ha_bound"])
        self.assertFalse(strip["playback"]["running"])
        self.assertEqual(self.disk()["light_states"]["strip"]["mode"], "direct")
        self.assertEqual(self.post("/api/start", light="strip")[0], 200)

    def test_first_start_sky_on_optional_ha_route_uses_configured_default(self):
        from test_adapter_ha_shared import fixture as ha_fixture
        def configure(runtime):
            adapter, _, _, _ = ha_fixture(sky=True)
            adapter.config = replace(adapter.config, light="sky")
            entry = runtime.registry.get("sky")
            runtime.registry._lights["sky"] = replace(entry, adapter=adapter,
                config=replace(entry.config, adapter=adapter.config))
        self.restart(configure=configure)
        self.assertFalse((self.directory / "settings.json").exists())
        self.assertEqual(self.library.runtime()["sky"]["mode"], "home-assistant")
        sky = next(e for e in self.get()[1]["lights"] if e["id"] == "sky")
        self.assertEqual(sky["mode"], "home-assistant")
        self.assertEqual(sky["connection"]["active"], "home-assistant")
        self.assertIsNone(sky["connection"]["blocked"])

    def test_maintenance_backoff_caps_resets_and_logs_only_transitions(self):
        self.assertEqual(self.post("/api/settings", brightness=19)[0], 200)
        now, attempts = [0.], []
        self.library.monotonic = lambda: now[0]
        def fail(stage):
            if stage == "before-file-fsync":
                attempts.append(now[0])
                raise OSError("private failure detail must not be logged")
        self.store.checkpoint = fail
        for delay in (1, 2, 4, 8, 16, 32, 60, 60):
            self.assertFalse(self.api.maintain())
            count = len(attempts)
            for _ in range(10):
                now[0] += delay / 20
                self.assertFalse(self.api.maintain())
            self.assertEqual(len(attempts), count)
            now[0] = attempts[-1] + delay
        self.assertEqual(attempts, [0, 1, 3, 7, 15, 31, 63, 123])
        self.assertEqual(self.logs, [lib.PERSISTENCE_FAILURE])
        self.store.checkpoint = lambda _: None
        self.assertTrue(self.api.maintain())
        self.assertEqual(self.logs, [lib.PERSISTENCE_FAILURE, "lightycon: state persistence recovered"])
        self.assertEqual(self.post("/api/settings", brightness=20)[0], 200)
        self.store.checkpoint = fail
        self.assertFalse(self.api.maintain())
        now[0] += 1
        self.assertFalse(self.api.maintain())
        self.assertEqual(attempts[-2:], [183, 184])
        self.assertEqual(self.logs.count(lib.PERSISTENCE_FAILURE), 2)
        self.store.checkpoint = lambda _: None

    def test_maintenance_repairs_without_any_dirty_runtime(self):
        self.store.checkpoint = lambda stage: (_ for _ in ()).throw(OSError()) if stage == "after-replace" else None
        self.assertEqual(self.post("/api/scenes/hide", id="rainbow"), (500, {"error": "persistence-failed"}))
        fixture.settle(self.library)
        self.assertTrue(self.library.repair_pending)
        self.assertEqual(self.api._persisted_runtime(self.api._runtime_capture()), self.api._saved_runtime)
        self.store.checkpoint = lambda _: None
        self.library.monotonic = lambda: float("inf")  # retry is due, without a wall-clock sleep
        self.assertTrue(self.api.maintain())
        self.assertFalse(self.library.repair_pending)
        self.assertNotIn("rainbow", self.disk()["hidden_builtins"])
        self.assertEqual(self.disk()["library_revision"], 0)
        self.assertEqual(self.post("/api/chosen", chosen="6")[0], 200)

    def test_busy_maintenance_is_not_a_persistence_failure(self):
        self.assertEqual(self.post("/api/settings", brightness=18)[0], 200)
        self.store.writer.acquire()
        try:
            for _ in range(10):
                self.assertFalse(self.api.maintain())
            self.assertEqual(self.logs, [])
            self.assertFalse(self.library.failure_streak)
            self.assertEqual(self.library.retry_at, 0)
        finally:
            self.store.writer.release()
        self.assertTrue(self.api.maintain())
        self.assertEqual(self.disk()["settings"]["brightness"], 18)

    def test_explicit_success_bypasses_backoff_and_resets_it(self):
        self.library.monotonic = lambda: 10.
        self.assertEqual(self.post("/api/settings", brightness=18)[0], 200)
        self.store.checkpoint = lambda stage: (_ for _ in ()).throw(OSError()) if stage == "before-file-fsync" else None
        self.assertFalse(self.api.maintain())
        self.assertEqual(self.library.retry_at, 11.)
        self.store.checkpoint = lambda _: None
        self.assertEqual(self.post("/api/chosen", chosen="6")[0], 200)
        self.assertEqual((self.library.retry_at, self.library.retry_delay), (0., 1.))
        self.assertEqual(self.logs, [lib.PERSISTENCE_FAILURE, lib.PERSISTENCE_RECOVERED])

    def test_close_repairs_clean_runtime_despite_backoff(self):
        replaced = []
        def fail(stage):
            if stage == "after-replace":
                replaced.append(True)
                raise OSError()
            if stage == "before-file-fsync" and replaced:
                raise OSError()  # repair cannot replace the rejected disk image
        self.store.checkpoint = fail
        self.assertEqual(self.post("/api/scenes/hide", id="rainbow"), (500, {"error": "persistence-failed"}))
        fixture.settle(self.library)
        self.assertTrue(self.library.repair_pending)
        self.assertEqual(self.api._persisted_runtime(self.api._runtime_capture()), self.api._saved_runtime)
        self.assertIn("rainbow", self.disk()["hidden_builtins"])
        self.store.checkpoint = lambda _: None
        self.api.close()
        self.assertFalse(self.library.repair_pending)
        self.assertNotIn("rainbow", self.disk()["hidden_builtins"])
        self.assertEqual(self.disk()["library_revision"], 0)

    def test_close_saves_latest_settings_and_end_without_a_maintenance_tick(self):
        self.assertEqual(self.post("/api/settings", brightness=26)[0], 200)
        with self.api.lock:
            self.api.clear("strip", self.fake.clock(), "foreign")
        self.assertFalse((self.directory / "settings.json").exists())
        self.api.close()
        self.assertEqual(self.disk()["settings"]["brightness"], 26)
        self.assertEqual(self.disk()["light_states"]["strip"]["last_end"]["reason"], "foreign")
        self.assertEqual(self.disk()["library_revision"], 0)

    def test_close_bounds_native_final_save_and_writer_wait(self):
        for busy in (False, True):
            with self.subTest(busy=busy):
                self.restart()
                self.assertEqual(self.post("/api/settings", brightness=27)[0], 200)
                entered, release = self.hold()
                if busy:
                    self.store.writer.acquire()
                started = time.monotonic()
                try:
                    self.api.close(timeout=.1)
                    self.assertLess(time.monotonic() - started, .5)
                    if not busy:
                        self.assertTrue(entered.wait(.5), "no final-save attempt")
                finally:
                    release.set()
                    if busy:
                        self.store.writer.release()
                fixture.settle(self.library)

    def test_background_save_keeps_newer_settings_dirty(self):
        self.assertEqual(self.post("/api/settings", brightness=21)[0], 200)
        entered, release = self.hold()
        result, _, saver = self.start(self.api.maintain)
        self.assertTrue(entered.wait(2))
        try:
            self.assertEqual(self.post("/api/settings", brightness=22)[0], 200)
        finally:
            release.set()
            saver.join(4)
        self.assertEqual(result, [True])
        self.assertEqual(self.disk()["settings"]["brightness"], 21)
        self.assertNotEqual(self.api._saved_runtime, self.api._persisted_runtime(self.api._runtime_capture()))
        self.assertTrue(self.api.maintain())
        self.assertEqual(self.disk()["settings"]["brightness"], 22)
        self.assertEqual(self.disk()["library_revision"], 0)

    def test_maintenance_repairs_committed_revision_and_independent_settings(self):
        self.store.checkpoint = lambda stage: (_ for _ in ()).throw(OSError()) if stage == "after-replace" else None
        self.assertEqual(self.post("/api/scenes/hide", id="rainbow"), (500, {"error": "persistence-failed"}))
        fixture.settle(self.library)
        self.assertTrue(self.library.repair_pending)
        self.assertEqual(self.post("/api/settings", brightness=32)[0], 200)
        self.assertEqual(self.post("/api/chosen", chosen="6"), (500, {"error": "persistence-failed"}))
        self.store.checkpoint = lambda _: None
        self.library.monotonic = lambda: float("inf")
        self.assertTrue(self.api.maintain())
        self.assertFalse(self.library.repair_pending)
        disk = self.disk()
        self.assertEqual(disk["library_revision"], 0)
        self.assertNotIn("rainbow", disk["hidden_builtins"])
        self.assertEqual(disk["settings"]["brightness"], 32)
        self.assertEqual(disk["chosen"], "4")

    def test_overlay_revalidates_current_geometry_after_disk_io(self):
        for change in ("coordinates", "membership", "unsupported"):
            with self.subTest(change=change):
                layout = self.get("/api/lights/area/layout")[1]["layout"]
                adapter = self.api.registry.get("area").adapter
                original = adapter.read_layout
                device = original(at=self.fake.clock())
                entered, release = self.hold("after-directory-fsync")
                result, _, writer = self.start(lambda: self.post("/api/lights/layout", light="area",
                    base_revision=layout["revision"], points=[dict(point=layout["path"]["points"][0]["id"], x=.2, y=.3)]))
                self.assertTrue(entered.wait(2))
                try:
                    if change == "unsupported":
                        from service.adapters.base import Layout
                        changed = Layout("unavailable", reason="invalid-layout")
                    elif change == "membership":
                        geometry = deepcopy(device.geometry)
                        geometry["channels"][0]["members"][0]["index"] = 10
                        changed = replace(device, geometry=geometry)
                    else:
                        path = deepcopy(device.path)
                        path["points"][0]["x"] = .2345
                        changed = replace(device, path=path)
                    adapter.read_layout = lambda *, at=None: changed
                finally:
                    release.set()
                    writer.join(4)
                try:
                    self.assertEqual(result, [(400 if change == "unsupported" else 409,
                                              {"error": "unsupported" if change == "unsupported" else "stale"})])
                    fixture.settle(self.library)
                    self.assertEqual(self.library.view()["library_revision"], 0)
                    self.assertNotIn("area", self.library.view()["layout_overlays"])
                    self.assertNotIn("area", self.disk()["layout_overlays"])
                finally:
                    adapter.read_layout = original

    def test_stale_overlay_base_and_expect_consume_the_library_counter(self):
        layout = self.get("/api/lights/area/layout")[1]["layout"]
        point = layout["path"]["points"][0]["id"]
        self.assertEqual(self.post("/api/lights/layout", light="area", base_revision=layout["revision"],
                                  points=[dict(point=point, x=.2, y=.3)])[0], 200)
        self.assertEqual(self.post("/api/lights/layout", light="area", base_revision=layout["revision"], reset=True),
                         (409, {"error": "stale"}))
        self.assertEqual(self.post("/api/lights/layout", light="area", base_revision=layout["revision"], reset=True, expect=0),
                         (409, {"error": "stale"}))
        self.assertEqual(self.library.view()["library_revision"], 1)

    def test_overlay_change_during_final_plan_projection_is_rechecked_before_publish(self):
        layout = self.get("/api/lights/area/layout")[1]["layout"]
        adapter = self.api.registry.get("area").adapter
        original = adapter.read_layout
        device = original(at=self.fake.clock())
        path = deepcopy(device.path)
        path["points"][0]["x"] = .2345
        changed = replace(device, path=path)
        entered, release = self.hold("after-directory-fsync")
        result, _, writer = self.start(lambda: self.post("/api/lights/layout", light="area",
            base_revision=layout["revision"], points=[dict(point=layout["path"]["points"][0]["id"], x=.2, y=.3)]))
        self.assertTrue(entered.wait(2))
        reads = []
        def drift(*, at=None):
            reads.append(True)
            return device if len(reads) == 1 else changed
        try:
            adapter.read_layout = drift
        finally:
            release.set()
            writer.join(4)
        try:
            self.assertEqual(result, [(409, {"error": "stale"})])
            fixture.settle(self.library)
            self.assertEqual(self.disk()["library_revision"], 0)
            self.assertNotIn("area", self.disk()["layout_overlays"])
        finally:
            adapter.read_layout = original

    def test_same_expect_concurrent_clients_publish_one_transaction(self):
        entered, release = self.hold()
        first, _, writer = self.start(lambda: self.post("/api/chosen", chosen="5", expect=0))
        self.assertTrue(entered.wait(2))
        second, _, waiter = self.start(lambda: self.api.handle(boundary.request("/api/chosen",
            dict(contract_version=3, expect=0, chosen="6"), client="aaaaaaaaaaaaaaaa")))
        release.set()
        writer.join(4)
        waiter.join(4)
        self.assertEqual(first[0][0], 200)
        self.assertEqual(second, [(409, {"error": "stale"})])
        self.assertEqual(self.disk()["chosen"], "5")
        self.assertEqual(self.disk()["library_revision"], 1)

    def test_api_calls_commit_with_controller_lock_released(self):
        commit = self.library.commit
        def unlocked(*args, **kwargs):
            acquired = threading.Event()
            def other_thread():
                with self.api.lock:
                    acquired.set()
            probe = threading.Thread(target=other_thread)
            probe.start()
            try:
                self.assertTrue(acquired.wait(1), "commit called under controller lock")
            finally:
                probe.join(2)
            return commit(*args, **kwargs)
        with mock.patch.object(self.library, "commit", side_effect=unlocked) as called:
            self.assertEqual(self.post("/api/chosen", chosen="5")[0], 200)
            self.assertEqual(self.post("/api/scenes/hide", id="rainbow")[0], 200)
            self.assertEqual(called.call_count, 2)

    def test_listed_only_stored_house_preference_survives_api_commit(self):
        lid = next(e.config.adapter.light for e in self.fake.registry if e.config.adapter.listed_only)
        self.library.state["light_states"][lid] = self.library._default_light(lid)
        self.library.state["light_states"][lid]["house_enabled"] = True
        for _ in range(2):
            status = self.post("/api/chosen", chosen="5")
            self.assertEqual(status[0], 200)
            self.assertFalse(next(e for e in status[1]["lights"] if e["id"] == lid)["house_enabled"])
            self.assertTrue(self.disk()["light_states"][lid]["house_enabled"])
            self.restart()

    def test_deadline_fences_a_blocked_api_writer_and_never_applies_late_effects(self):
        self.assertEqual(self.post("/api/start", light="strip")[0], 200)
        before = self.state()
        entered, release = self.hold("after-replace")
        request = boundary.request("/api/scenes/hide", dict(contract_version=3, expect=0, id="rainbow"))
        request["received_at"] = self.fake.clock().mono - 2.8
        result, done, writer = self.start(lambda: self.api.handle(request))
        self.assertTrue(entered.wait(2))
        try:
            self.assertTrue(done.wait(1), "request waited for blocked native I/O past its fence")
            self.assertEqual(result, [(500, {"error": "persistence-failed"})])
            self.assertEqual(self.state(), before)
            self.assertFalse(self.get()[1]["library_pending"])
        finally:
            release.set()
            writer.join(4)
        fixture.settle(self.library)
        self.assertEqual(self.state(), before)
        self.assertEqual(self.disk()["library_revision"], 0)
        self.assertNotIn("rainbow", self.disk()["hidden_builtins"])

    def test_plain_memory_library_implements_the_controller_transaction_protocol(self):
        library = MemoryLibrary(boundary.fake.factory_catalogue(self.fake.clock().wall))
        api = APIv3(self.fake.registry, library, clock=self.fake.clock)
        self.addCleanup(lambda: getattr(api, "close", lambda: None)())
        self.assertEqual(api.handle(boundary.request("/api/chosen", dict(contract_version=3, chosen="6")))[0], 200)
        self.assertEqual(library.view()["library_revision"], 1)
        self.assertEqual(library.view()["light_states"]["pendant"]["chosen"], "6")
        library.fail = True
        self.assertEqual(api.handle(boundary.request("/api/scenes/hide", dict(contract_version=3, id="rainbow"), counter=2)),
                         (500, {"error": "persistence-failed"}))
        self.assertEqual(api.playbacks["pendant"]["settings"]["program"], "rainbow")


if __name__ == "__main__":
    unittest.main()
