"""Loopback wire, isolated storage and deterministic QA controls for v3."""

from copy import deepcopy
from dataclasses import replace
import http.client
import io
import json
import os
import stat
from pathlib import Path
import socket
import subprocess
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_api_v3 import fake, request
from service.api_v3 import AdapterError, encode_response


class FakeControlsTests(unittest.TestCase):
    def setUp(self):
        self.runtime = fake.Runtime()
        self.addCleanup(self.runtime.close)

    def control(self, value):
        return self.runtime.handle(request("/__fake/control", value, counter=None))

    def post(self, path, **value):
        self.counter = getattr(self, "counter", 0) + 1
        return self.runtime.handle(request(path, dict(contract_version=3, **value), counter=self.counter))

    def sky(self):
        return next(l for l in self.runtime.api.status()["lights"] if l["id"] == "sky")

    def test_sky_direct_initial_truth_and_owner_key_lifecycle(self):
        sky = self.sky()
        self.assertEqual((sky["mode"], sky["state"], sky["paired"], sky["connection"]["active"],
                          sky["connection"]["blocked"], sky["connection"]["direct_paired"]),
                         ("direct", "needs-secret", False, None, "needs-secret", False))
        self.assertEqual((sky["capabilities"]["pairing"], sky["capabilities"]["transport"]), ("owner-secret", None))
        self.assertEqual((sky["layout"]["status"], sky["layout"]["reason"]), ("unavailable", "not-paired"))
        self.assertEqual((sky["effects"]["status"], sky["effects"]["reason"]), ("unsupported", "not-supported"))
        self.assertEqual(self.post("/api/pairing/start", light="sky"), (503, {"error": "needs-secret"}))
        self.assertEqual(self.control(dict(action="button", light="sky")), (400, {"error": "bad-request"}))
        self.assertEqual(self.control(dict(action="fault", light="sky", kind="owner-key-provisioned")), (200, {"ok": True}))
        sky = self.sky()
        self.assertEqual((sky["state"], sky["paired"], sky["connection"]["active"], sky["capabilities"]["transport"]),
                         ("ready", True, "direct", "lmsp"))
        self.assertEqual(self.post("/api/pairing/start", light="sky"), (200, dict(contract_version=3, paired=True)))
        self.control(dict(action="fault", light="sky", kind="unauthorized"))
        self.assertEqual((self.sky()["state"], self.sky()["paired"]), ("needs-secret", False))
        self.control(dict(action="fault", light="sky", kind="none"))
        self.assertFalse(self.sky()["paired"])
        self.control(dict(action="fault", light="sky", kind="owner-key-provisioned"))
        self.assertTrue(self.sky()["paired"])
        for kind in ("owner-key-provisioned", "sky-display-unverified", "ha-sky-bound"):
            self.assertEqual(self.control(dict(action="fault", light="strip-listed", kind=kind)), (400, {"error": "listed-only"}))
            self.assertEqual(self.control(dict(action="fault", light="strip", kind=kind)), (400, {"error": "bad-request"}))

    def test_sky_verified_pixel_canvas_and_no_direct_effects(self):
        self.control(dict(action="fault", light="sky", kind="owner-key-provisioned"))
        sky = self.sky()
        self.assertTrue(sky["capabilities"]["colour"])
        self.assertTrue(sky["capabilities"]["spatial"])
        self.assertFalse(sky["capabilities"]["effects"])
        layout = self.runtime.handle(request("/api/lights/sky/layout"))[1]["layout"]
        self.assertEqual((layout["status"], layout["path"]["coordinate_space"]), ("ready", "sky-pixel-canvas"))
        self.assertEqual(layout["geometry"]["fidelity"], "canvas")
        self.assertIsNone(layout["geometry"]["tiles"])
        self.assertEqual({p["id"] for p in layout["path"]["points"]},
                         {"pixel:0:0", "pixel:1:0", "pixel:0:1", "pixel:1:1"})
        self.assertEqual(self.control(dict(action="fault", light="sky", kind="colour-frame"))[0], 200)
        frame = self.runtime.handle(request("/api/lights/sky/frame"))[1]["frame"]
        self.assertEqual([s["point"] for s in frame["samples"]], [p["id"] for p in layout["path"]["points"]])
        self.assertEqual(frame["sent"]["route"], "direct")
        before = self.runtime.capture()
        for effect in ("sky:" + "a" * 64, "ha:" + "a" * 64):
            self.assertEqual(self.post("/api/effects/play", light="sky", effect=effect), (400, {"error": "unsupported"}))
        self.assertEqual(self.runtime.capture(), before)

    def test_sky_approximate_off_readback_and_restore_on_start_or_default(self):
        self.control(dict(action="fault", light="sky", kind="owner-key-provisioned"))
        adapter = self.runtime.registry.get("sky").adapter
        for restore in ("start", "default", "start"):
            display = deepcopy(adapter._sky_display)
            self.assertEqual(self.post("/api/stop", light="sky", look="off")[0], 200)
            minimum = display.get("brightness_limit", display["brightness_range"])["min"]
            self.assertEqual((adapter._actual_state["stream"], adapter._sky_display["brightness"],
                              adapter._sky_display["brightness_mode"]), ("stopped", minimum, "manual"))
            operations = [e.operation for e in adapter.events][-3:]
            self.assertEqual(operations, ["release", "read", "off"])
            self.assertEqual(self.post("/api/stop", light="sky", look="off")[0], 200)
            self.assertEqual(adapter._sky_restore, display)  # repeated off must not lose restore
            code, _ = (self.post("/api/start", light="sky") if restore == "start"
                       else self.post("/api/stop", light="sky", look="default"))
            self.assertEqual(code, 200)
            expected = (dict(display, brightness=self.runtime.api.playbacks["sky"]["settings"]["brightness"],
                             brightness_mode="manual") if restore == "default" else display)
            self.assertEqual(adapter._sky_display, expected)  # A12 default uses saved percent in manual mode
            self.assertIsNone(adapter._sky_restore)
            adapter._sky_display.pop("brightness_limit", None)  # range minimum fallback

    def test_sky_unvalidated_display_refuses_off_without_control(self):
        self.control(dict(action="fault", light="sky", kind="owner-key-provisioned"))
        self.control(dict(action="fault", light="sky", kind="sky-display-unverified"))
        self.assertFalse(self.sky()["capabilities"]["on_off"])
        self.assertTrue(self.sky()["capabilities"]["colour"])
        before = self.runtime.capture()
        self.assertEqual(self.post("/api/stop", light="sky", look="off"), (400, {"error": "unsupported"}))
        self.assertEqual(self.runtime.capture(), before)
        self.assertFalse(self.sky()["playback"]["running"])
        self.control(dict(action="fault", light="sky", kind="none"))
        self.assertTrue(self.sky()["capabilities"]["on_off"])

    def test_sky_off_capture_capacity_refuses_before_mutation(self):
        self.control(dict(action="fault", light="sky", kind="owner-key-provisioned"))
        adapter = self.runtime.registry.get("sky").adapter
        while True:
            try:
                adapter.events.append(fake.Capture("sky", "effect", self.runtime.clock().mono))
            except AdapterError as error:
                self.assertEqual(error.word, "size-limit")
                break
        before = deepcopy((adapter._actual_state, adapter._sky_display, adapter._sky_restore, self.runtime.capture()))
        self.assertEqual(self.post("/api/stop", light="sky", look="off"), (400, {"error": "size-limit"}))
        self.assertEqual((adapter._actual_state, adapter._sky_display, adapter._sky_restore, self.runtime.capture()), before)

    def test_sky_optional_ha_binding_is_explicit_and_route_specific(self):
        before = deepcopy((self.runtime.library.view(), self.runtime.api.generations, self.runtime.capture()))
        for mode, fallback in (("home-assistant", False), ("direct", True)):
            self.assertEqual(self.post("/api/lights/connection", light="sky", mode=mode, fallback=fallback),
                             (400, {"error": "ha-unbound"}))
        self.assertEqual((self.runtime.library.view(), self.runtime.api.generations, self.runtime.capture()), before)
        self.control(dict(action="fault", light="sky", kind="ha-sky-bound"))
        self.assertEqual(self.sky()["state"], "needs-secret")  # binding never switches route
        self.assertEqual(self.post("/api/lights/connection", light="sky", mode="home-assistant")[0], 200)
        self.assertEqual((self.sky()["state"], self.sky()["capabilities"]["transport"]), ("ready", "ha-rest"))
        self.assertFalse(self.sky()["connection"]["direct_paired"])
        adapter = self.runtime.registry.get("sky").adapter
        for surface in ("effect-list", "current"):
            self.runtime._refresh(adapter, surface)
        effect = adapter.read_effects().items[0].id
        self.assertTrue(effect.startswith("ha:"))
        self.assertEqual(self.post("/api/effects/play", light="sky", effect=effect)[0], 200)
        self.control(dict(action="fault", light="sky", kind="ha-unbound"))
        self.assertEqual((self.sky()["state"], self.sky()["connection"]["blocked"]), ("unsupported", "ha-unbound"))
        self.control(dict(action="fault", light="sky", kind="none"))
        self.assertFalse(self.sky()["connection"]["ha_bound"])
        self.control(dict(action="fault", light="sky", kind="owner-key-provisioned"))
        self.assertEqual(self.post("/api/lights/connection", light="sky", mode="direct")[0], 200)
        self.assertEqual(self.sky()["effects"]["reason"], "not-supported")

    def test_participation_dispatches_then_look_and_effect_join_after_post(self):
        self.post("/api/settings", light="strip", end="off")
        self.post("/api/scenes/target", id="rainbow", light="strip", target={"source": "self"})
        effect = self.runtime.registry.get("panels").adapter.read_effects().items[0].id
        self.post("/api/scenes/target", id="rainbow", light="panels", target={"source": "effect", "effect": effect})
        self.post("/api/lights/participation", light="panels", enabled=False)
        self.assertEqual(self.post("/api/house/start", program="rainbow")[0], 200)
        self.assertEqual(self.post("/api/lights/participation", light="strip", enabled=False)[0], 200)
        self.assertTrue(any(e["light"] == "strip" and e["operation"] == "off" for e in self.runtime.capture()["events"]))
        code, reply = self.post("/api/lights/participation", light="panels", enabled=True)
        self.assertEqual(code, 200)
        panels = next(l for l in reply["lights"] if l["id"] == "panels")
        self.assertTrue(panels["house_enabled"])
        self.assertTrue(panels["playback"]["running"])
        self.assertIsNone(panels["playback"]["now"]["sent"])
        current = next(l for l in self.runtime.handle(request())[1]["lights"] if l["id"] == "panels")
        self.assertEqual(current["playback"]["now"]["sent"]["effect"]["id"], effect)
        self.assertTrue(any(e["light"] == "panels" and e["operation"] == "effect" for e in self.runtime.capture()["events"]))
        self.assertEqual(self.runtime.api.house.intents, [])

    def test_participation_busy_owner_defers_to_tick_without_library_wait(self):
        self.post("/api/settings", light="strip", end="off")
        self.post("/api/scenes/target", id="rainbow", light="strip", target={"source": "self"})
        self.post("/api/house/start", program="rainbow")
        owner = self.runtime.registry.get("strip").adapter.config.credential_owner
        permit = self.runtime.api.controller_permits[owner]
        permit.acquire()
        try:
            self.assertEqual(self.post("/api/lights/participation", light="strip", enabled=False)[0], 200)
            self.assertTrue(any(i.light == "strip" for i in self.runtime.api.house.intents))
            self.assertFalse(any(e["light"] == "strip" and e["operation"] == "off" for e in self.runtime.capture()["events"]))
            self.assertEqual(self.post("/api/chosen", light="strip", chosen="1")[0], 200)
        finally:
            permit.release()
        self.runtime.advance(1)
        self.assertTrue(any(e["light"] == "strip" and e["operation"] == "off" for e in self.runtime.capture()["events"]))
        self.assertEqual(self.runtime.api.house.intents, [])

    def test_effect_target_edit_drains_replan_after_durable_post(self):
        self.post("/api/scenes/target", id="rainbow", light="panels", target={"source": "self"})
        self.assertEqual(self.post("/api/house/start", program="rainbow")[0], 200)
        effect = self.runtime.registry.get("panels").adapter.read_effects().items[0].id
        code, reply = self.post("/api/scenes/target", id="rainbow", light="panels", target={"source": "effect", "effect": effect})
        self.assertEqual(code, 200)
        panels = next(l for l in reply["lights"] if l["id"] == "panels")
        self.assertIsNone(panels["playback"]["now"]["sent"])
        committed = encode_response(reply)
        status = self.runtime.handle(request())[1]
        current = next(l for l in status["lights"] if l["id"] == "panels")
        self.assertEqual(current["playback"]["now"]["sent"]["effect"]["id"], effect)
        self.assertEqual(status["library_revision"], reply["library_revision"])
        self.assertEqual(encode_response(reply), committed)
        self.assertTrue(any(e["light"] == "panels" and e["operation"] == "effect" for e in self.runtime.capture()["events"]))

    def test_quarantine_tick_clears_by_synthetic_proof_without_relaxation_or_resume(self):
        self.post("/api/start", light="strip")
        self.control(dict(action="fault", light="strip", kind="timeout-after-write"))
        adapter = self.runtime.registry.get("strip").adapter
        epoch = adapter.snapshot().quarantine.epoch
        self.assertEqual(adapter.truth().connection["blocked"], "ambiguous-command")
        self.assertEqual(self.post("/api/stop", light="strip", look="off"), (503, {"error": "ambiguous-command"}))
        self.runtime.advance(9)
        self.assertEqual(adapter.snapshot().quarantine.epoch, epoch)
        self.runtime.advance(1)
        snapshot = adapter.snapshot()
        self.assertIsNone(snapshot.quarantine)
        self.assertEqual(snapshot.reconciliation.epoch, epoch)
        self.assertFalse(snapshot.reconciliation.cleared_by_relaxation)
        self.assertEqual(adapter.truth().state, "ready")
        self.assertFalse(self.runtime.api.playbacks["strip"]["running"])
        self.assertIsNone(adapter.read_frame()["frame"])

    def test_control_closed_shapes_and_capture_minimization(self):
        before = self.runtime.capture()
        for value in ({"action": "advance", "seconds": -1}, {"action": "advance", "seconds": True},
                      {"action": "advance", "seconds": 86401}, {"action": "reset", "extra": True},
                      {"action": "fault", "light": "strip", "kind": "other"}, {"action": "button", "light": "unknown"}):
            self.assertEqual(self.control(value), (400, {"error": "bad-request"}))
        self.assertEqual(self.runtime.capture(), before)
        self.assertEqual(self.control({"action": "advance", "seconds": 10}), (200, {"ok": True}))
        code, capture = self.runtime.handle(request("/__fake/capture"))
        self.assertEqual(code, 200)
        self.assertEqual(capture.keys(), {"events"})
        for event in capture["events"]:
            self.assertEqual(event.keys(), {"light", "operation", "at", "points"})
            self.assertIsInstance(event["points"], list)
            self.assertGreaterEqual(event["at"], 0)
        self.assertNotIn("light.reference", json.dumps(capture))

    def test_verified_panels_default_and_unverified_temporary_output(self):
        api = self.runtime.api
        def post(path, counter, **value):
            return self.runtime.handle(request(path, dict(contract_version=3, **value), counter=counter))
        self.assertEqual(post("/api/stop", 1, light="panels", look="default")[0], 200)
        self.assertEqual(self.control(dict(action="fault", light="panels", kind="colour-frame"))[0], 200)
        self.assertEqual(post("/api/start", 2, light="panels")[0], 200)
        self.assertEqual(self.control(dict(action="fault", light="panels", kind="temporary-display-unverified"))[0], 200)
        light = next(l for l in api.status()["lights"] if l["id"] == "panels")
        self.assertTrue(light["capabilities"]["on_off"])
        self.assertFalse(light["capabilities"]["colour"])
        self.assertFalse(light["capabilities"]["spatial"])
        before = self.runtime.capture()
        self.assertEqual(post("/api/start", 3, light="panels"), (400, {"error": "unsupported"}))
        self.assertEqual(post("/api/stop", 4, light="panels", look="default"), (400, {"error": "unsupported"}))
        self.assertEqual(post("/api/stop", 5, light="panels", look="warm"), (400, {"error": "unsupported"}))
        self.assertEqual(self.control(dict(action="fault", light="panels", kind="colour-frame")), (400, {"error": "unsupported"}))
        self.assertEqual(self.runtime.capture(), before)
        self.assertFalse(api.playbacks["panels"]["running"])
        self.assertEqual(post("/api/effects/play", 6, light="panels", effect=self.runtime.registry.get("panels").adapter.read_effects().items[0].id)[0], 200)
        self.assertEqual(post("/api/stop", 7, light="panels", look="off")[0], 200)
        self.control(dict(action="fault", light="panels", kind="none"))
        self.assertEqual(post("/api/stop", 8, light="panels", look="default")[0], 200)
        # A QA kind cannot become an application control or leak in status.
        self.assertEqual(post("/api/start", 9, light="panels", kind="temporary-display-unverified"), (400, {"error": "bad-request"}))
        self.assertNotIn("temporary-display-unverified", encode_response(api.status()).decode())

    def test_pendant_has_no_reviewed_ha_profile_and_refusal_preserves_direct(self):
        api = self.runtime.api
        before = deepcopy((api.playbacks, api.generations, self.runtime.library.view()))
        for counter, mode, fallback in ((1, "home-assistant", False), (2, "direct", True)):
            value = dict(contract_version=3, light="pendant", mode=mode, fallback=fallback)
            self.assertEqual(self.runtime.handle(request("/api/lights/connection", value, counter=counter)), (400, {"error": "ha-unbound"}))
        self.assertEqual((api.playbacks, api.generations, self.runtime.library.view()), before)
        light = api.status()["lights"][0]
        self.assertEqual((light["state"], light["connection"]["active"], light["connection"]["blocked"], light["connection"]["ha_bound"]), ("ready", "direct", None, False))
        adapter = self.runtime.registry.get("pendant").adapter
        # Model a previously configured HA route whose review profile is absent.
        adapter.config = replace(adapter.config, mode="home-assistant")
        adapter._obs = replace(adapter._obs, selected="home-assistant")
        light = api.status()["lights"][0]
        self.assertEqual((light["state"], light["paired"], light["reachable"], light["connection"]["active"], light["connection"]["blocked"]), ("unsupported", False, False, None, "ha-unbound"))

    def test_capture_retains_actual_control_older_than_read_window(self):
        self.runtime.handle(request("/api/effects/play", dict(contract_version=3, light="strip", effect="wled:0")))
        event = next(e for e in self.runtime.capture()["events"] if e["operation"] == "effect")
        self.runtime.advance(3600)
        self.assertIn(event, self.runtime.capture()["events"])
        self.assertTrue(all(e["operation"] != "read" or e["at"] >= 3540 for e in self.runtime.capture()["events"]))

    def test_large_advance_matches_incremental_observations_and_timer(self):
        other = fake.Runtime()
        self.addCleanup(other.close)
        for runtime in (self.runtime, other):
            runtime.handle(request("/api/settings", dict(contract_version=3, light="strip", duration=1, end="off")))
            runtime.handle(request("/api/start", dict(contract_version=3, light="strip")))
        self.runtime.advance(1000)
        for _ in range(1000):
            other.advance(1)
        self.assertEqual(self.runtime.api.status(), other.api.status())
        self.assertEqual(self.runtime.capture(), other.capture())

    def test_idle_advance_coalesces_unobservable_ticks(self):
        with patch.object(self.runtime, "_refresh", wraps=self.runtime._refresh) as refresh:
            self.runtime.advance(86400)
        self.assertLess(refresh.call_count, 500)
        self.assertEqual(self.runtime.clock().mono, 86400)
        self.assertTrue(all(entry.adapter.observe().checked_at == self.runtime.clock().wall for entry in self.runtime.registry))

    def test_virtual_refresh_is_independent_of_reader_polls(self):
        self.control({"action": "advance", "seconds": 301})
        api = self.runtime.api
        for light in api.status()["lights"]:
            if light["id"] == "sky":
                self.assertEqual((light["layout"]["status"], light["layout"]["reason"]), ("unavailable", "not-paired"))
            else:
                self.assertEqual(light["layout"]["status"], "ready")
        before = self.runtime.capture()
        for _ in range(10):
            self.assertEqual(self.runtime.handle(request())[0], 200)
        self.assertEqual(self.runtime.capture(), before)
        self.assertEqual(self.runtime.clock().mono, 301)

    def test_button_pairing_and_expired_job_cannot_save(self):
        self.control({"action": "fault", "light": "panels", "kind": "unauthorized"})
        code, value = self.runtime.handle(request("/api/pairing/start", {"contract_version": 3, "light": "panels"}))
        self.assertEqual((code, value), (202, dict(contract_version=3, paired=False)))
        self.control({"action": "advance", "seconds": 30})
        self.assertEqual(self.control({"action": "button", "light": "panels"})[0], 200)
        self.assertFalse(self.runtime.registry.get("panels").adapter.pairing_status())
        self.assertEqual(self.runtime.handle(request("/api/pairing/start", {"contract_version": 3, "light": "panels"}, counter=2))[0], 202)
        self.assertEqual(self.control({"action": "button", "light": "panels"})[0], 200)
        self.assertTrue(self.runtime.registry.get("panels").adapter.pairing_status())
        before = self.runtime.capture()
        self.assertEqual(self.control({"action": "button", "light": "panels-listed"}), (400, {"error": "listed-only"}))
        self.assertEqual(self.runtime.capture(), before)

    def test_safety_faults_refuse_without_new_control(self):
        faults = {"offline": "device-unreachable", "external-sync": "syncing", "claim-race": "syncing",
                  "timeout-before-write": "device-unreachable", "timeout-after-write": "ambiguous-command", "throttle": "device-unreachable"}
        for counter, (kind, error) in enumerate(faults.items(), 1):
            self.control({"action": "fault", "light": "strip", "kind": "none"})
            self.control({"action": "fault", "light": "strip", "kind": kind})
            before = self.runtime.capture()
            code, value = self.runtime.handle(request("/api/start", dict(contract_version=3, light="strip"), counter=counter))
            self.assertEqual(value, {"error": error})
            self.assertEqual(code, 409 if error == "syncing" else 503)
            self.assertEqual(self.runtime.capture(), before)
        self.control({"action": "fault", "light": "strip", "kind": "none"})
        self.assertFalse(self.runtime.api.playbacks["strip"]["running"])

    def test_all_disk_stages_preserve_revision_and_repair_disk(self):
        for counter, kind in enumerate(("disk-before-replace", "disk-after-replace", "disk-directory-fsync"), 1):
            self.assertEqual(self.control({"action": "fault", "light": "strip", "kind": kind})[0], 200)
            code, value = self.runtime.handle(request("/api/chosen", dict(contract_version=3, chosen="5", expect=0), counter=counter))
            self.assertEqual((code, value), (500, {"error": "persistence-failed"}))
            self.assertEqual(self.runtime.api.status()["library_revision"], 0)
            self.assertEqual(self.runtime.api.status()["chosen"], "4")
            state = json.loads((self.runtime.library.directory / "snapshot.json").read_text())
            self.assertEqual(state["library_revision"], 0)
            self.assertFalse(state["library_pending"])
            self.assertEqual(list(self.runtime.library.directory.glob("candidate-*")), [])
        self.assertEqual(self.control({"action": "reset"})[0], 200)
        self.assertEqual(self.runtime.handle(request("/api/chosen", dict(contract_version=3, chosen="5", expect=0), counter=4))[0], 200)
        self.assertEqual(self.runtime.library.writes[-3:], ["file-fsync", "replace", "directory-fsync"])
        self.assertEqual((self.runtime.library.directory / "snapshot.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.runtime.library.directory.stat().st_mode & 0o777, 0o700)

    def test_reset_clears_only_fake_state_and_operations(self):
        code, value = self.runtime.handle(request("/api/chosen", dict(contract_version=3, chosen="5"), counter=100))
        self.assertEqual(code, 200)
        directory = self.runtime.library.directory
        self.assertEqual(self.control({"action": "reset"}), (200, {"ok": True}))
        self.assertNotEqual(self.runtime.library.directory, directory)
        self.assertFalse(directory.exists())
        self.assertEqual(self.runtime.api.status()["library_revision"], 0)
        self.assertEqual(self.runtime.api.status()["chosen"], "4")
        self.assertEqual(self.runtime.handle(request("/api/chosen", dict(contract_version=3, chosen="5"), counter=1))[0], 200)

    def test_fake_controls_are_absent_in_production_dispatcher(self):
        for r in (request("/__fake/capture"), request("/__fake/control", {"action": "reset"})):
            self.assertEqual(self.runtime.api.handle(r), (404, {"error": "bad-request"}))

    def test_timer_and_foreign_fault_never_restart_automatically(self):
        self.runtime.handle(request("/api/settings", dict(contract_version=3, light="strip", duration=1, end="off")))
        self.runtime.handle(request("/api/start", dict(contract_version=3, light="strip")))
        self.control({"action": "advance", "seconds": 60})
        p = self.runtime.api.playbacks["strip"]
        self.assertFalse(p["running"])
        self.assertEqual(p["last_end"]["reason"], "timer")
        self.assertEqual(self.runtime.registry.get("strip").adapter.events[-1].operation, "off")
        self.runtime.handle(request("/api/start", dict(contract_version=3, light="strip"), counter=2))
        self.control({"action": "fault", "light": "strip", "kind": "external-sync"})
        self.control({"action": "fault", "light": "strip", "kind": "none"})
        self.control({"action": "advance", "seconds": 30})
        self.assertFalse(self.runtime.api.playbacks["strip"]["running"])

    def test_faults_compose_and_none_is_light_local_disk_independent(self):
        for light, kind in (("strip", "offline"), ("area", "offline"), ("area", "unauthorized"), ("strip", "disk-before-replace")):
            self.assertEqual(self.control(dict(action="fault", light=light, kind=kind))[0], 200)
        self.assertEqual(self.runtime.registry.get("strip").adapter.truth().state, "offline")
        self.assertEqual(self.runtime.handle(request("/api/pairing/start", dict(contract_version=3, light="area"))), (503, {"error": "device-unreachable"}))
        self.control(dict(action="fault", light="strip", kind="none"))
        self.assertEqual(self.runtime.registry.get("strip").adapter.truth().state, "ready")
        self.assertEqual(self.runtime.registry.get("area").adapter.truth().state, "unpaired")
        self.assertEqual(self.runtime.handle(request("/api/chosen", dict(contract_version=3, chosen="5")))[0], 200)

    def test_idle_faults_and_no_auth_wled_fault_do_not_fabricate_end(self):
        api = self.runtime.api
        before = deepcopy((api.playbacks["area"], api.generations["area"]))
        self.control(dict(action="fault", light="area", kind="offline"))
        self.assertEqual((api.playbacks["area"], api.generations["area"]), before)
        self.runtime.handle(request("/api/start", dict(contract_version=3, light="strip")))
        before = deepcopy((api.playbacks["strip"], api.generations["strip"]))
        self.control(dict(action="fault", light="strip", kind="unauthorized"))
        self.assertEqual((api.playbacks["strip"], api.generations["strip"]), before)

    def test_fault_and_timer_cannot_rewrite_detached_house_history(self):
        api = self.runtime.api
        self.runtime.handle(request("/api/scenes/target", dict(contract_version=3, id="rainbow", light="strip", target={"source": "self"})))
        self.runtime.handle(request("/api/house/start", dict(contract_version=3, program="rainbow"), counter=2))
        self.runtime.handle(request("/api/start", dict(contract_version=3, light="strip"), counter=3))
        def member():
            return next(m for m in api.house.status()["members"] if m["light"] == "strip")
        before = deepcopy(member())
        self.control(dict(action="fault", light="strip", kind="offline"))
        self.assertEqual(member(), before)
        self.control(dict(action="fault", light="strip", kind="none"))
        self.runtime.handle(request("/api/settings", dict(contract_version=3, light="strip", duration=1), counter=4))
        self.runtime.handle(request("/api/start", dict(contract_version=3, light="strip"), counter=5))
        self.control(dict(action="advance", seconds=60))
        self.assertEqual(member(), before)

    def test_long_capture_retains_exact_shape_and_recent_window_with_bounded_bursts(self):
        self.control(dict(action="advance", seconds=86400))
        code, capture = self.runtime.handle(request("/__fake/capture"))
        self.assertEqual(code, 200)
        self.assertEqual(capture.keys(), {"events"})
        self.assertTrue(capture["events"])
        self.assertTrue(all(e["at"] >= 86340 for e in capture["events"]))
        self.assertLessEqual(len(encode_response(capture)), 131072)
        from service.adapters.memory import Capture
        adapter = self.runtime.registry.get("strip").adapter
        event = Capture("strip", "colour", 86400, tuple("seg:0:" + str(i) for i in range(1000)))
        adapter.events.append(event)
        before = list(adapter.events)
        with self.assertRaises(fake.AdapterError) as caught:
            adapter.events.append(event)
        self.assertEqual(caught.exception.word, "size-limit")
        self.assertEqual(adapter.events, before)
        self.runtime.advance(61)
        self.assertIn(event, adapter.events)
        self.assertLessEqual(len(encode_response(self.runtime.capture())), 131072)

    def test_skipped_observations_stay_due_and_retry_next_tick(self):
        adapter = self.runtime.registry.get("strip").adapter
        checked = adapter.observe().checked_at
        with adapter._admission:
            adapter._transport_busy = True
        self.runtime.advance(10)
        self.assertEqual(adapter.observe().checked_at, checked)
        self.assertIn(("strip", "health"), self.runtime.due)
        self.assertIn(("strip", "current"), self.runtime.due)
        with adapter._admission:
            adapter._transport_busy = False
            adapter._admission.notify_all()
        self.runtime.advance(1)
        self.assertEqual(adapter.observe().checked_at, self.runtime.clock().wall)
        self.assertNotIn(("strip", "health"), self.runtime.due)
        self.assertNotIn(("strip", "current"), self.runtime.due)

    def test_colour_fixture_preserves_visible_selection_and_never_uses_hidden_rainbow(self):
        api = self.runtime.api
        self.runtime.handle(request("/api/settings", dict(contract_version=3, light="strip", program="sea")))
        self.runtime.handle(request("/api/scenes/hide", dict(contract_version=3, id="rainbow"), counter=2))
        self.assertEqual(self.control(dict(action="fault", light="strip", kind="colour-frame"))[0], 200)
        self.assertEqual(api.playbacks["strip"]["settings"]["program"], "sea")
        self.assertEqual(api.playbacks["strip"]["now"]["sent"]["program"], "sea")
        self.assertTrue(api.playbacks["strip"]["running"])

    def test_disk_fault_clears_only_with_none_on_its_injecting_light(self):
        self.control(dict(action="fault", light="strip", kind="disk-before-replace"))
        self.control(dict(action="fault", light="area", kind="none"))
        self.assertEqual(self.runtime.handle(request("/api/chosen", dict(contract_version=3, chosen="5")))[0], 500)
        self.control(dict(action="fault", light="strip", kind="none"))
        self.assertEqual(self.runtime.handle(request("/api/chosen", dict(contract_version=3, chosen="5"), counter=2))[0], 200)
        self.assertEqual(self.runtime.library.state["library_revision"], 1)

    def test_disk_injections_compose_per_light_and_kind(self):
        for light, kind in (("strip", "disk-before-replace"), ("area", "disk-after-replace")):
            self.control(dict(action="fault", light=light, kind=kind))
        self.assertEqual(self.runtime.library.fault, "disk-after-replace")
        self.control(dict(action="fault", light="area", kind="none"))
        self.assertEqual(self.runtime.library.fault, "disk-before-replace")
        self.assertEqual(set(self.runtime.disk_faults), {("strip", "disk-before-replace")})
        self.control(dict(action="fault", light="strip", kind="none"))
        self.assertIsNone(self.runtime.library.fault)

    def test_capture_capacity_refuses_control_before_device_mutation(self):
        from service.adapters.memory import Capture
        adapter = self.runtime.registry.get("strip").adapter
        event = Capture("strip", "effect", self.runtime.clock().mono)
        while True:
            try:
                adapter.events.append(event)
            except fake.AdapterError as error:
                self.assertEqual(error.word, "size-limit")
                break
        before = deepcopy((adapter._actual_state, self.runtime.capture()))
        result = self.runtime.handle(request("/api/effects/play",
            dict(contract_version=3, light="strip", effect="wled:0")))
        self.assertEqual(result, (400, {"error": "size-limit"}))
        self.assertEqual((adapter._actual_state, self.runtime.capture()), before)

    def test_repair_pending_blocks_later_writes_even_after_fault_clear(self):
        library = self.runtime.library
        with patch.object(library, "_save", side_effect=OSError()) as save:
            self.assertEqual(self.runtime.handle(request("/api/chosen", dict(contract_version=3, chosen="5")))[0], 500)
            self.assertTrue(library.repair_pending)
            count = save.call_count
            self.assertEqual(self.runtime.handle(request("/api/chosen", dict(contract_version=3, chosen="6"), counter=2)), (500, {"error": "persistence-failed"}))
            self.assertEqual(save.call_count, count)
        self.assertEqual(library.state["library_revision"], 0)

    def test_real_directory_fsync_precedes_committed_publication(self):
        calls = []
        original = os.fsync
        def sync(fd):
            calls.append("directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file")
            self.assertEqual(self.runtime.library.state["library_revision"], 0)
            original(fd)
        with patch.object(fake.os, "fsync", side_effect=sync):
            self.assertEqual(self.runtime.handle(request("/api/chosen", dict(contract_version=3, chosen="5")))[0], 200)
        self.assertEqual(calls, ["file", "directory"])
        self.assertEqual(self.runtime.library.state["library_revision"], 1)

    def test_pending_fixture_and_sky_initial_no_direct_key(self):
        sky = next(l for l in self.runtime.api.status()["lights"] if l["id"] == "sky")
        self.assertEqual((sky["mode"], sky["state"], sky["connection"]["active"]), ("direct", "needs-secret", None))
        self.assertFalse(sky["paired"])
        self.assertFalse(sky["connection"]["direct_paired"])
        self.control(dict(action="fault", light="strip", kind="library-pending"))
        for path in ("/api/status", "/api/house/status", "/api/scenes/rainbow/targets"):
            code, value = self.runtime.handle(request(path))
            self.assertEqual(code, 200)
            self.assertTrue(value["library_pending"])
            self.assertEqual(value["library_revision"], 0)

    def test_reader_colour_pendant_receipts_interval_and_listed_safety(self):
        from service.adapters.base import revision
        self.control(dict(action="fault", light="sky", kind="owner-key-provisioned"))
        for light in ("strip", "pendant", "sky"):
            self.assertEqual(self.control(dict(action="fault", light=light, kind="colour-frame"))[0], 200)
            playback = next(l for l in self.runtime.api.status()["lights"] if l["id"] == light)["playback"]
            self.assertEqual(playback["now"]["interval"], 1)
            self.assertIsNotNone(playback["now"]["sent"])
            if light == "pendant":
                self.assertEqual(playback["lamps"], dict(up="online", down="online"))
                self.assertEqual(playback["now"]["sent"].keys(), {"up", "down", "program", "round", "brightness", "offset", "transition", "plays", "direction"})
            else:
                frame = self.runtime.handle(request("/api/lights/" + light + "/frame"))[1]["frame"]
                self.assertTrue(frame["samples"])
                digest = frame["sent"].pop("frame")
                self.assertEqual(digest, revision(frame))
        before = self.runtime.capture()
        self.assertEqual(self.control(dict(action="fault", light="strip-listed", kind="colour-frame")), (400, {"error": "listed-only"}))
        self.assertEqual(self.runtime.capture(), before)

    def test_reader_refusal_fixtures_and_house_size_cache_words(self):
        for kind, word, code in (("sync-unknown", "sync-unknown", 503), ("ha-unbound", "ha-unbound", 400),
                                  ("layout-size-limit", "layout-size-limit", 400), ("cache-stale", "cache-stale", 503),
                                  ("deadline-exceeded", "deadline-exceeded", 503)):
            self.control(dict(action="reset"))
            light = "sky" if kind == "ha-unbound" else "strip"
            if kind == "ha-unbound":
                self.control(dict(action="fault", light="sky", kind="ha-sky-bound"))
                self.assertEqual(self.runtime.handle(request("/api/lights/connection",
                    dict(contract_version=3, light="sky", mode="home-assistant")))[0], 200)
            self.control(dict(action="fault", light=light, kind=kind))
            self.assertEqual(self.runtime.handle(request("/api/start", dict(contract_version=3, light=light))), (code, {"error": word}))
            if kind in ("layout-size-limit", "cache-stale"):
                self.runtime.handle(request("/api/scenes/target", dict(contract_version=3, id="rainbow", light="strip", target={"source": "self"})))
                code, action = self.runtime.handle(request("/api/house/start", dict(contract_version=3, program="rainbow"), counter=2))
                result = next(r for r in action["results"] if r["light"] == "strip")
                self.assertEqual(result, dict(light="strip", outcome="refused", reason="size-limit" if kind == "layout-size-limit" else "cache-stale"))

    def test_fallback_is_configured_preference_and_active_route_independent(self):
        self.runtime.handle(request("/api/lights/connection", dict(contract_version=3, light="strip", mode="direct", fallback=True)))
        self.control(dict(action="fault", light="strip", kind="active-fallback"))
        light = next(l for l in self.runtime.api.status()["lights"] if l["id"] == "strip")
        self.assertEqual((light["mode"], light["connection"]["active"], light["connection"]["reason"]), ("direct", "home-assistant", "direct-unavailable"))
        self.assertTrue(light["connection"]["fallback"])
        self.assertEqual(self.runtime.handle(request("/api/start", dict(contract_version=3, light="strip")))[0], 200)
        generation = self.runtime.api.generations["strip"]
        self.assertEqual(self.runtime.handle(request("/api/lights/connection", dict(contract_version=3, light="strip", mode="home-assistant"), counter=2))[0], 200)
        self.assertEqual(self.runtime.api.generations["strip"], generation)
        self.assertTrue(self.runtime.api.playbacks["strip"]["running"])
        self.control(dict(action="reset"))
        self.runtime.handle(request("/api/lights/connection", dict(contract_version=3, light="strip", mode="direct", fallback=True)))
        self.runtime.handle(request("/api/start", dict(contract_version=3, light="strip")))
        self.control(dict(action="fault", light="strip", kind="active-fallback"))
        adapter = self.runtime.registry.get("strip").adapter
        self.assertEqual(adapter.route, "direct")
        self.assertFalse(self.runtime.api.playbacks["strip"]["running"])
        self.control(dict(action="advance", seconds=10))
        self.assertEqual(adapter.route, "home-assistant")
        self.assertFalse(self.runtime.api.playbacks["strip"]["running"])

    def test_side_sources_and_orientation_unconfirmed_state_refusals(self):
        panels = self.runtime.handle(request("/api/lights/panels/layout"))[1]["layout"]["geometry"]["panels"]
        self.assertEqual({p["side_source"] for p in panels}, {"device", "nominal", "placeholder"})
        self.assertEqual(next(p for p in panels if p["side_source"] == "nominal")["side_length"], 100)
        self.assertEqual(next(p for p in panels if p["side_source"] == "placeholder")["side_length"], 1)
        self.control(dict(action="fault", light="panels", kind="orientation-unconfirmed"))
        layout = self.runtime.handle(request("/api/lights/panels/layout"))[1]["layout"]
        self.assertEqual(layout, dict(status="unavailable", observed_at=None, revision=None, reason="orientation-unconfirmed", geometry=None, path=None))
        light = next(l for l in self.runtime.api.status()["lights"] if l["id"] == "panels")
        self.assertFalse(light["capabilities"]["spatial"])
        self.assertEqual(self.runtime.handle(request("/api/start", dict(contract_version=3, light="panels"))), (400, {"error": "unsupported"}))
        self.runtime.handle(request("/api/scenes/target", dict(contract_version=3, id="rainbow", light="panels", target={"source": "self"})))
        action = self.runtime.handle(request("/api/house/start", dict(contract_version=3, program="rainbow"), counter=2))[1]
        self.assertEqual(next(r for r in action["results"] if r["light"] == "panels"), dict(light="panels", outcome="refused", reason="unsupported"))
        effect = self.runtime.registry.get("panels").adapter.read_effects().items[0].id
        self.assertEqual(self.runtime.handle(request("/api/effects/play", dict(contract_version=3, light="panels", effect=effect), counter=3))[0], 200)

    def test_orientation_precedence_and_zero_rotation_after_clear(self):
        self.control(dict(action="fault", light="panels", kind="orientation-unconfirmed"))
        adapter = self.runtime.registry.get("panels").adapter
        self.assertEqual(adapter._layout.geometry["global_orientation"], 45)
        self.control(dict(action="fault", light="panels", kind="layout-size-limit"))
        self.assertEqual(adapter.read_layout().reason, "size-limit")
        self.runtime.handle(request("/api/lights/connection", dict(contract_version=3, light="panels", mode="home-assistant")))
        self.assertEqual(adapter.read_layout().reason, "home-assistant")
        self.control(dict(action="fault", light="panels", kind="none"))
        self.runtime.handle(request("/api/lights/connection", dict(contract_version=3, light="panels", mode="direct"), counter=2))
        self.control(dict(action="advance", seconds=300))
        self.assertEqual(adapter.read_layout().status, "ready")
        self.assertEqual(adapter.read_layout().geometry["global_orientation"], 0)
        from service.adapters.memory import panel_side_length
        for value in (-1, None):
            with self.assertRaises(AdapterError):
                panel_side_length(value, 2)

    def test_factory_seasons_resolve_again_without_mutating_the_library(self):
        before = deepcopy(self.runtime.library.state)
        first = self.runtime.api.status()["programs"]
        self.runtime.clock.advance(370 * 86400)
        second = self.runtime.api.status()["programs"]
        self.assertNotEqual(next(p for p in first if p["id"] == "christmas")["season"], next(p for p in second if p["id"] == "christmas")["season"])
        self.assertEqual(self.runtime.library.state, before)


class HTTPParserTests(unittest.TestCase):
    """Exercise the real HTTP parser/handler using bytes, without binding a socket."""
    def setUp(self):
        self.runtime = fake.Runtime()
        self.addCleanup(self.runtime.close)

    def wire(self, data):
        handler = object.__new__(fake.Handler)
        handler.server = SimpleNamespace(runtime=self.runtime)
        handler.client_address = ("127.0.0.1", 1)
        handler.connection = SimpleNamespace(settimeout=lambda _: None)
        handler.rfile, handler.wfile = io.BytesIO(data), io.BytesIO()
        handler.close_connection = True
        handler.handle_one_request()
        head, body = handler.wfile.getvalue().split(b"\r\n\r\n", 1)
        return int(head.split()[1]), head, body

    def test_action_header_precedes_framing_and_head_has_no_body(self):
        code, _, body = self.wire(b"POST /api/start HTTP/1.1\r\nHost: 127.0.0.1\r\nTransfer-Encoding: chunked\r\n\r\n")
        self.assertEqual((code, json.loads(body)), (403, {"error": "bad-request"}))
        code, headers, body = self.wire(b"HEAD /api/status HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        self.assertEqual((code, body), (501, b""))
        self.assertIn(b"Cache-Control: no-store", headers)

    def test_overlong_request_line_uses_closed_error_status(self):
        code, _, body = self.wire(b"GET /" + b"x" * 65536 + b" HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        self.assertEqual((code, json.loads(body)), (400, {"error": "bad-request"}))


class WireTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.server = fake.Server()
        except PermissionError as exc:
            raise unittest.SkipTest("loopback bind unavailable in this sandbox") from exc
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(3)

    def setUp(self):
        self.server.runtime.reset()

    def call(self, method="GET", path="/api/status", value=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=3)
        body = encode_response(value) if value is not None else None
        fields = {"X-Farbspiel": "1", "Content-Type": "application/json", "X-Farbspiel-Op": "0123456789abcdef.1"}
        fields.update(headers or {})
        try:
            conn.request(method, path, body=body, headers=fields)
            reply = conn.getresponse()
            return reply.status, json.loads(reply.read()), dict(reply.getheaders())
        finally:
            conn.close()

    def test_status_wire_headers(self):
        code, status, headers = self.call()
        self.assertEqual(code, 200)
        self.assertEqual(status["contract_version"], 3)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Content-Type"], "application/json")

    def test_presses_pairing_effect_and_capture_over_http(self):
        self.assertEqual(self.call("POST", "/__fake/control", dict(action="fault", light="sky", kind="owner-key-provisioned"))[0], 200)
        for i, light in enumerate(("pendant", "area", "panels", "sky", "strip"), 1):
            code, value, _ = self.call("POST", "/api/pairing/start", dict(contract_version=3, light=light), {"X-Farbspiel-Op": f"0123456789abcdef.{i}"})
            self.assertEqual((code, value), (200, dict(contract_version=3, paired=True)))
        code, _, _ = self.call("POST", "/api/effects/play", dict(contract_version=3, light="strip", effect="wled:0"))
        self.assertEqual(code, 200)
        code, capture, _ = self.call(path="/__fake/capture")
        self.assertEqual(code, 200)
        self.assertTrue(any(e["operation"] == "effect" for e in capture["events"]))

    def test_reject_host_origin_action_header_and_methods(self):
        for headers in ({"Host": "192.0.2.10"}, {"Origin": "http://192.0.2.10"}, {"Sec-Fetch-Site": "cross-site"}, {"X-Farbspiel": "0"}):
            self.assertEqual(self.call("POST", "/api/start", dict(contract_version=3), headers)[0], 403)
        self.assertEqual(self.call("OPTIONS")[0], 403)
        self.assertEqual(self.call("PUT")[0], 501)

    def test_declared_oversized_body_refused_before_read(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=3)
        try:
            conn.putrequest("POST", "/api/start")
            conn.putheader("X-Farbspiel", "1")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", "1025")
            conn.endheaders()
            reply = conn.getresponse()  # No body sent: proves the pre-read bound.
            self.assertEqual(reply.status, 400)
            self.assertEqual(json.loads(reply.read()), {"error": "size-limit"})
        finally:
            conn.close()

    def test_duplicate_content_length_and_json_keys(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=3)
        try:
            conn.putrequest("POST", "/api/start")
            conn.putheader("X-Farbspiel", "1")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", "2")
            conn.putheader("Content-Length", "2")
            conn.endheaders()
            reply = conn.getresponse()
            self.assertEqual(reply.status, 400)
            reply.read()
        finally:
            conn.close()
        self.assertEqual(self.call("POST", "/__fake/control", {"action": "advance", "seconds": 10})[0], 200)


class IsolationTests(unittest.TestCase):
    def test_nonloopback_bind_and_inherited_service_environment_fail_closed(self):
        with self.assertRaises(ValueError):
            fake.guards.loopback("192.0.2.1")
        script = "import runpy; runpy.run_path('tests/fakes/lights_fake_v3.py', run_name='__main__')"
        child_environment = os.environ.copy()
        child_environment["FARBSPIEL_TEST_GUARD"] = "synthetic"
        result = subprocess.run([sys.executable, "-c", script], cwd=Path(__file__).parents[1],
                                env=child_environment, capture_output=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"real service environment is set", result.stderr)

    def test_process_audit_guard_blocks_network_before_syscall(self):
        source = """
import importlib.util, socket
s=importlib.util.spec_from_file_location('guard','tests/fakes/lights_fake_v3.py')
m=importlib.util.module_from_spec(s)
s.loader.exec_module(m)
m.guards.guard_network()
for operation in (lambda: socket.socket().connect(('192.0.2.1',9)), lambda: socket.getaddrinfo('example.invalid',9)):
    try:
        operation()
    except PermissionError:
        continue
    raise SystemExit(2)
"""
        result = subprocess.run([sys.executable, "-c", source], cwd=Path(__file__).parents[1], capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
