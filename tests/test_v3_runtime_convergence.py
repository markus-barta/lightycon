"""Merged owning-module seams over isolated stores and existing device fakes."""

from copy import deepcopy
from contextlib import closing
from dataclasses import asdict
import inspect
from itertools import count
import json
import sys
import time
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from service import farbspiel, library_v3, v3_runtime as v3
from service.adapters import hue, pendant
from service.adapters.base import AdapterError, DispatchContext, connection_truth
from service.adapters.memory import ManualClock
from fakes.hue_bridge_fake import HueBridgeFake, HueTLSFake
from test_adapter_pendant import Fixture, Receipt, profile
from test_v3_runtime import Clock, Files, light
from test_v3_runtime_http import memory_request
from test_v3_runtime_r6 import ModuleAdapter


class RuntimeConvergence(unittest.TestCase):
    def setUp(self):
        self.files, self.clock = Files(), Clock()
        self.counter = 0
        self.addCleanup(self.files.close)

    def runtime(self, **kwargs):
        runtime = v3.Runtime(self.files.config(), producer=farbspiel, clock=self.clock, **kwargs)
        self.addCleanup(runtime.close)
        return runtime

    def post(self, runtime, path, **value):
        self.counter += 1
        raw = memory_request(farbspiel, SimpleNamespace(v3_runtime=runtime), "POST", path,
                             dict(contract_version=3, **value), operation=self.counter)
        head, body = raw.split(b"\r\n\r\n", 1)
        return int(head.split()[1]), json.loads(body)

    def pendant_runtime(self, *, recovery_profile=True, start=True):
        f = Fixture(self, clock=self.clock, recovery_profile=recovery_profile)
        recovery = self.files.root / "pendant-recovery.json"
        recovery.write_text("{}")
        recovery.chmod(0o600)
        self.files.value["lights"] = [light()]
        self.files.value["lights"][0].update(credential_file=str(f.authority), options=dict(
            pendant_topics=list(f.binding.topics), pendant_recovery_file=str(recovery),
            pendant_recovery_profile=asdict(profile())))
        if not recovery_profile:
            self.files.value["lights"][0]["options"].pop("pendant_recovery_profile")
        with patch.object(pendant, "build_runtime_adapter", wraps=pendant.build_runtime_adapter) as builder:
            runtime = self.runtime()
            self.assertEqual(builder.call_count, 1)
            self.assertIs(builder.call_args.kwargs["clock"], self.clock)
            self.assertTrue(callable(builder.call_args.kwargs["on_foreign"]))
        adapter = runtime.registry.get("pendant").adapter
        self.assertIs(type(adapter), pendant.PendantAdapter)
        self.assertIs(adapter.clock, self.clock)
        class Marker:
            @property
            def value(inner):
                return json.loads(recovery.read_text())
        f.mqtt.store = Marker()
        adapter._mqtt_module = f.mqtt
        self.assertEqual(f.mqtt.clients, [])  # construction cannot connect
        if start:
            runtime.scheduler.work("pendant")  # actual tick(context) starts health
            self.assertEqual(runtime.scheduler.errors, 0)
            self.assertEqual(adapter.truth().state, "ready")
        return runtime, adapter, f.mqtt

    def test_unreviewed_paho_startup_preserves_not_paired_precedence_and_one_warning(self):
        runtime, adapter, mqtt = self.pendant_runtime(start=False)
        adapter._mqtt_module = None
        mqtt.socks = None
        package = SimpleNamespace(__version__="3.0.0", client=mqtt)
        with patch.dict(sys.modules, {"paho": SimpleNamespace(mqtt=package), "paho.mqtt": package,
                                    "paho.mqtt.client": mqtt}), self.assertLogs(
                "service.adapters.pendant", level="WARNING") as logs:
            for _ in range(3):
                runtime.scheduler.work("pendant")
                self.clock.advance(5)
        self.assertEqual([r.getMessage() for r in logs.records],
                         ["pendant.unsupported-mqtt-library version-class=other"])
        status = runtime.api.status()
        entry = status["lights"][0]
        # §2 orders absent authority before unsupported functionality; the
        # dependency warning diagnoses why broker validation cannot start.
        self.assertEqual((entry["state"], entry["connection"]["blocked"]), ("unpaired", "not-paired"))
        self.assertFalse(entry["paired"])
        self.assertFalse(entry["reachable"])
        self.assertEqual(entry["playback"]["mqtt"], "disconnected")
        self.assertEqual(mqtt.clients, [])
        self.assertEqual(runtime.scheduler.errors, 0)

    def test_pendant_credential_startup_refusals_have_public_not_paired_status(self):
        for check in ("missing", "custody", "parse"):
            with self.subTest(check=check):
                runtime, adapter, mqtt = self.pendant_runtime(start=False)
                with closing(runtime):
                    authority = adapter._binding.credential_file
                    if check == "missing":
                        # The runtime validated the synthetic file before startup.
                        authority.rename(authority.with_name("synthetic-private-saved"))
                    elif check == "custody":
                        authority.chmod(0o644)
                    else:
                        authority.write_text("MQTT_USER=synthetic-private-user\n")
                    with self.assertLogs("service.adapters.pendant", level="WARNING") as logs:
                        for _ in range(3):
                            runtime.scheduler.work("pendant")
                            self.clock.advance(5)
                    self.assertEqual([r.getMessage() for r in logs.records],
                                     ["pendant.not-paired check=" + check])
                    status = runtime.api.status()
                    entry = status["lights"][0]
                    self.assertEqual((entry["state"], entry["connection"]["blocked"]), ("unpaired", "not-paired"))
                    self.assertFalse(entry["paired"])
                    self.assertFalse(entry["reachable"])
                    self.assertEqual((status["mqtt"], entry["playback"]["mqtt"]), ("disconnected", "disconnected"))
                    self.assertEqual(mqtt.clients, [])
                    self.assertEqual(runtime.scheduler.errors, 0)
                    public = repr((logs.records, status, adapter, adapter._binding, adapter.snapshot()))
                    for forbidden in (str(authority.parent), "synthetic-private", "synthetic-fixture", "127.0.0.1"):
                        self.assertNotIn(forbidden, public)

    def paint_no_profile_frames(self, runtime, adapter, client, count):
        for _ in range(count):
            due = runtime.next_frame.get("pendant", self.clock().mono)
            self.clock.advance(max(0, due - self.clock().mono))
            if self.clock().mono - adapter._last_refresh >= 5:
                result = adapter.refresh("health", context=DispatchContext(self.clock().mono + 3, lambda: True))
                self.assertIsNone(result.error)
            settings = asdict(runtime.api.play_settings("pendant"))
            phase = runtime.api.phase("pendant", self.clock())
            programs = {settings["program"]: runtime.api.recipe("pendant", settings["program"])}
            expected = farbspiel.step_payloads(settings, phase, programs)
            before = len(client.calls)
            runtime.paint("pendant")
            self.assertEqual(client.calls[before:], [(topic + "/set", expected[lamp], dict(qos=0, retain=False))
                for lamp, topic in zip(("up", "down"), adapter._binding.topics)])
            status = runtime.api.status()
            self.assertTrue(status["running"])
            self.assertEqual(status["now"]["sent"], adapter.pendant_snapshot()["sent"])
            self.assertEqual(status["now"], status["lights"][0]["playback"]["now"])

    def status_row(self, runtime):
        status = runtime.api.status()
        row = status["lights"][0]
        self.assertEqual((status["mqtt"], status["lamps"]), (row["playback"]["mqtt"], row["playback"]["lamps"]))
        return row["state"], row["reachable"], row["connection"]["blocked"], status["mqtt"]

    def during_status(self, runtime, event):
        """Yield each point inside the next status request at which `event` lands once."""
        api, registry, landed = runtime.api, runtime.registry, set()
        def land():
            if name not in landed:
                landed.add(name)
                self.clock.advance(.02)
                event()
                self.clock.advance(.02)
        playback, entries = api._playback, registry.status_entries
        def before_playback(light, at):
            land()
            return playback(light, at)
        def before_entries(*args, **kwargs):
            land()
            return entries(*args, **kwargs)
        def after_entries(*args, **kwargs):
            rows = entries(*args, **kwargs)
            land()
            return rows
        for name, target, attribute, hook in (("before playback", api, "_playback", before_playback),
                ("before entries", registry, "status_entries", before_entries),
                ("after entries", registry, "status_entries", after_entries)):
            with self.subTest(event=event.__name__, lands=name), patch.object(target, attribute, hook):
                yield name

    def pendant_health(self, adapter):
        return adapter.refresh("health", context=DispatchContext(self.clock().mono + 3, lambda: True))

    def test_status_never_shows_offline_while_health_is_renewed(self):
        # OPS-1069: the request's time is captured before the SUBACK arrives.
        runtime, adapter, _ = self.pendant_runtime(recovery_profile=False)
        renewed = []
        def renewal():
            renewed.append(self.pendant_health(adapter).error)
        for _ in range(4):
            self.clock.advance(10)
            for _ in self.during_status(runtime, renewal):
                self.assertEqual(self.status_row(runtime), ("ready", True, None, "connected"))
                self.clock.advance(10)
        self.assertEqual(renewed, [None] * 12)

    def test_status_still_shows_a_real_outage_at_once_and_a_silent_one_after_thirty_seconds(self):
        runtime, adapter, mqtt = self.pendant_runtime(recovery_profile=False)
        client, topic = mqtt.clients[-1], adapter._binding.topics[0] + "/availability"
        lost = ("offline", False, "device-unreachable", "disconnected")
        ready = ("ready", True, None, "connected")
        # Silent: no SUBACK any more. Valid through 30 s as before, then offline.
        self.clock.advance(10)
        self.assertIsNone(self.pendant_health(adapter).error)
        client.ack_health = False
        health = adapter.observe().direct_health
        self.clock.advance(health + 29.99 - self.clock().mono)
        self.assertEqual(self.status_row(runtime), ready)
        self.clock.advance(.02)
        self.assertEqual(self.status_row(runtime)[:3], lost[:3])
        client.ack_health = True
        self.assertIsNone(self.pendant_health(adapter).error)
        # A disconnect or a lamp outage shows in the very request it lands in.
        def disconnect():
            adapter._on_disconnect(client, None)
        for _ in self.during_status(runtime, disconnect):
            self.assertEqual(self.status_row(runtime), lost)
            client.connect()
            self.assertEqual(self.status_row(runtime), ready)
        def lamp_offline():
            client.message(topic, b"offline")
        for _ in self.during_status(runtime, lamp_offline):
            self.assertEqual(self.status_row(runtime)[:3], lost[:3])
            self.assertEqual(runtime.api.status()["lamps"]["up"], "offline")
            client.message(topic, b"online")
            self.clock.advance(6)
            self.assertIsNone(self.pendant_health(adapter).error)
            self.assertEqual(self.status_row(runtime), ready)

    def test_status_stays_offline_when_health_is_renewed_during_a_lamp_outage(self):
        runtime, adapter, mqtt = self.pendant_runtime(recovery_profile=False)
        client = mqtt.clients[-1]
        client.message(adapter._binding.topics[1] + "/availability", b"offline")
        def suback_alone():  # its refresh has given up, so nothing clears health afterwards
            adapter._subscribe(client)
            self.assertIsNotNone(adapter.observe().direct_health)
        for _ in self.during_status(runtime, suback_alone):
            row = runtime.api.status()["lights"][0]
            self.assertEqual((row["state"], row["reachable"], row["playback"]["mqtt"], row["playback"]["lamps"]["down"]),
                             ("offline", False, "connected", "offline"))

    def test_status_shows_the_sent_frame_that_belongs_to_the_same_moment(self):
        runtime, adapter, mqtt = self.pendant_runtime(recovery_profile=False)
        client = mqtt.clients[-1]
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        self.paint_no_profile_frames(runtime, adapter, client, 1)
        def disconnect():
            adapter._on_disconnect(client, None)
        for _ in self.during_status(runtime, disconnect):
            status = runtime.api.status()
            playback = status["lights"][0]["playback"]
            self.assertEqual((status["lights"][0]["state"], playback["mqtt"], playback["lamps"], playback["now"]["sent"]),
                             ("offline", "disconnected", dict(up="unknown", down="unknown"), None))
            self.assertIsNone(status["now"]["sent"])
            client.connect()
            self.clock.advance(2)  # beyond the frame floor
            runtime.next_frame["pendant"] = 0
            self.paint_no_profile_frames(runtime, adapter, client, 1)
            self.assertIsNotNone(runtime.api.status()["now"]["sent"])

    def test_status_snapshot_leaves_command_admission_unchanged(self):
        # A command is still judged by its own request time (OPS-1086).
        runtime, adapter, mqtt = self.pendant_runtime(recovery_profile=False)
        self.clock.advance(10)
        at = self.clock()
        self.clock.advance(.04)
        self.assertIsNone(self.pendant_health(adapter).error)
        self.assertEqual(self.status_row(runtime)[0], "ready")
        for truth in (adapter.truth(at=at), adapter.owner_intent_truth(at=at)):
            self.assertEqual(truth, connection_truth(adapter.config, adapter.observe(), at))
            self.assertEqual(truth.connection["blocked"], "device-unreachable")
        with self.assertRaises(AdapterError):
            runtime.api.preflight("pendant", at=at)
        with patch.object(adapter, "status_snapshot", side_effect=AssertionError("display only")):
            runtime.api.preflight("pendant", at=self.clock())
            with runtime.api.lock:
                runtime.api.begin("pendant", self.clock())
            runtime.paint("pendant")
        self.assertTrue(adapter._owned)
        self.assertEqual(len(mqtt.clients[-1].calls), 2)

    def test_pendant_recovery_file_uses_storage_clock_with_arbitrary_adapter_origin(self):
        self.clock = ManualClock(wall=1800000000, mono=37)
        # Separate the storage clock's origin without freezing process-wide
        # timeout loops. Every pendant-local reading advances, even in a wait.
        storage_time = SimpleNamespace(time=lambda: self.clock().wall,
                                       monotonic=count(50000, .001).__next__)
        with patch.object(pendant, "time", storage_time):
            runtime, adapter, mqtt = self.pendant_runtime(recovery_profile=False)
            self.assertEqual(self.post(runtime, "/api/start")[0], 200)
            runtime.paint("pendant")
            self.assertEqual(len(mqtt.clients[-1].calls), 2)
            self.assertFalse(adapter._journal_failed)
            journal = adapter._store.load()
            self.assertEqual(journal["version"], 1)
            self.assertEqual(journal["pending"], {})
            self.assertFalse(journal["quarantined"])
            self.assertIsNone(journal["no_profile_hold"])
            runtime.close()

    def test_no_profile_continuous_animation_keeps_v2_payloads_and_native_fades(self):
        runtime, adapter, mqtt = self.pendant_runtime(recovery_profile=False)
        self.assertIsNone(adapter._profile)
        self.assertEqual(self.post(runtime, "/api/settings", round=24, brightness=37, offset=117,
                                   transition=43, direction="reverse", plays="pingpong")[0], 200)
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        self.paint_no_profile_frames(runtime, adapter, mqtt.clients[-1], 48)
        self.assertTrue(any(body["transition"] > .3 for _, body, _ in mqtt.clients[-1].calls))

    def test_no_profile_a10_http_start_waits_for_window_then_publishes_only_new_intent_once(self):
        # Whole-second origins keep the exact 600 s boundary independent of
        # host uptime and float precision changes as monotonic time advances.
        self.clock = ManualClock(wall=1800000000, mono=37)
        runtime, adapter, mqtt = self.pendant_runtime(recovery_profile=False)
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        receipt = Receipt(published=False)
        def expire_once():
            receipt.hook = lambda: None
            self.clock.advance(3)
        receipt.hook = expire_once
        mqtt.clients[-1].script = [receipt]
        runtime.paint("pendant")
        started = self.clock()
        self.assertIsNotNone(adapter.snapshot().quarantine)
        self.assertFalse(runtime.api.status()["running"])
        self.clock.advance(33)
        for _ in range(2):
            self.assertIsNone(adapter.tick(context=DispatchContext(self.clock().mono + 3, lambda: True)).error)
        client = mqtt.clients[-1]
        self.assertEqual(client.calls, [])
        self.clock.advance(599 - (self.clock().mono - started.mono))
        self.assertEqual((self.clock().wall - started.wall, self.clock().mono - started.mono), (599, 599))
        adapter.refresh("health", context=DispatchContext(self.clock().mono + 3, lambda: True))
        code, body = self.post(runtime, "/api/start")
        self.assertEqual((code, body["error"]), (503, "ambiguous-command"))
        self.clock.advance(1)
        self.assertEqual((self.clock().wall - started.wall, self.clock().mono - started.mono), (600, 600))
        runtime.engine["pendant"] = dict(timer_look="default", colour=dict(ct=370),
                                         generation=runtime.api.generations["pendant"])
        runtime.paint("pendant")
        adapter.tick(context=DispatchContext(self.clock().mono + 3, lambda: True))
        self.assertFalse(runtime.api.status()["running"])
        self.assertEqual(client.calls, [])
        self.assertEqual(runtime.api.status()["lights"][0]["connection"]["blocked"], "ambiguous-command")
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        self.assertEqual(client.calls, [])  # admission never clears or publishes
        runtime.paint("pendant")
        self.assertEqual(len(client.calls), 2)
        self.assertTrue(all(body["state"] == "ON" and "brightness" in body for _, body, _ in client.calls))
        self.assertIsNone(adapter.snapshot().quarantine)
        self.assertIsNone(runtime.api.status()["lights"][0]["connection"]["blocked"])
        runtime.paint("pendant")
        adapter.tick(context=DispatchContext(self.clock().mono + 3, lambda: True))
        self.assertEqual(len(client.calls), 2)

    def test_no_profile_a10_http_look_clears_after_window_without_starting_playback(self):
        runtime, adapter, mqtt = self.pendant_runtime(recovery_profile=False)
        mqtt.clients[-1].script = [Receipt(rc=7)]
        result = adapter.set_power(False, context=DispatchContext(self.clock().mono + 3, lambda: True))
        self.assertEqual(result.error, "ambiguous-command")
        self.clock.advance(33)
        for _ in range(2):
            adapter.tick(context=DispatchContext(self.clock().mono + 3, lambda: True))
        self.clock.advance(600)
        adapter.refresh("health", context=DispatchContext(self.clock().mono + 3, lambda: True))
        client = mqtt.clients[-1]
        self.assertEqual(client.calls, [])
        self.assertEqual(self.post(runtime, "/api/stop", look="default")[0], 200)
        self.assertEqual(len(client.calls), 2)
        self.assertTrue(all(body["state"] == "ON" and "color_temp" in body for _, body, _ in client.calls))
        self.assertFalse(runtime.api.status()["running"])
        self.assertIsNone(adapter.snapshot().quarantine)

    def test_no_profile_continuous_hard_animation_includes_ct_and_full_state_every_frame(self):
        runtime, adapter, mqtt = self.pendant_runtime(recovery_profile=False)
        self.assertEqual(self.post(runtime, "/api/settings", program="nikolaus", round=12,
                                   brightness=37, transition=0, offset=180)[0], 200)
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        self.paint_no_profile_frames(runtime, adapter, mqtt.clients[-1], 48)
        commands = [body for _, body, _ in mqtt.clients[-1].calls]
        self.assertTrue(any("color_temp" in body for body in commands))
        self.assertTrue(any("color" in body for body in commands))
        self.assertTrue(all(body["state"] == "ON" and body["brightness"] == 94
                            and body["transition"] == .3 for body in commands))

    def test_no_profile_person_off_mid_animation_ends_foreign_without_another_frame(self):
        self.assert_no_profile_foreign_stops_animation(dict(state="OFF"))

    def test_no_profile_foreign_colour_mid_animation_ends_without_another_frame(self):
        self.assert_no_profile_foreign_stops_animation(dict(state="ON", color=dict(hue=270, saturation=70)))

    def assert_no_profile_foreign_stops_animation(self, command):
        self.clock = ManualClock(wall=1800000000, mono=37)
        runtime, adapter, mqtt = self.pendant_runtime(recovery_profile=False)
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        client = mqtt.clients[-1]
        self.paint_no_profile_frames(runtime, adapter, client, 4)
        before = len(client.calls)
        takeover = 1800000010.12345  # forward decimal tie after the four frames
        self.assertGreater(takeover, self.clock().wall)
        self.clock.wall = takeover
        client.message(adapter._binding.topics[0] + "/set", command)
        # The callback fences the adapter immediately; the controller merges
        # its queued summary without blocking the MQTT receipt thread.
        runtime.process_events()
        status = runtime.api.status()
        self.assertFalse(status["running"])
        self.assertEqual(status["last_end"], dict(at=1800000010.1234, reason="foreign", look="none"))
        self.assertIsNone(status["now"]["sent"])
        runtime.paint("pendant")
        runtime.process_events()
        for _ in range(10):
            self.clock.advance(1)
            runtime.paint("pendant")
        expected = [(adapter._binding.topics[0] + "/set", dict(state="OFF"),
                     dict(qos=0, retain=False))] if command.get("state") == "OFF" else []
        self.assertEqual(client.calls[before:], expected)

    def test_default_library_commits_and_restores_all_configured_lights_idle(self):
        runtime = self.runtime()
        self.assertIs(type(runtime.library), library_v3.Library)
        self.assertEqual(set(runtime.library.configs), {"pendant", "strip"})
        self.assertIs(runtime.library.lock, runtime.api.lock)
        self.assertEqual(runtime.library.capture, runtime.api._runtime_capture)
        self.assertTrue(runtime.library_durable)
        self.assertEqual(runtime.library.store.state_dir, str(self.files.state))
        self.assertFalse((self.files.state / "settings.json").exists())
        code, result = self.post(runtime, "/api/scenes/hide", id="rainbow", expect=0)
        self.assertEqual(code, 200, result.get("error"))
        self.assertEqual(result["library_revision"], 1)
        self.assertEqual(self.post(runtime, "/api/settings", light="strip", brightness=31)[0], 200)
        runtime.close()
        self.assertFalse(runtime.api._maintenance_thread.is_alive())
        snapshot = json.loads((self.files.state / "settings.json").read_text())
        self.assertEqual(snapshot["storage_version"], 3)
        self.assertEqual(snapshot["light_states"]["strip"]["settings"]["brightness"], 31)
        runtime = self.runtime()
        self.assertEqual(runtime.library.view()["library_revision"], 1)
        self.assertEqual(runtime.api.playbacks["strip"]["settings"]["brightness"], 31)
        self.assertTrue(any(p["id"] == "rainbow" for p in runtime.library.view()["hidden_programs"]))
        self.assertTrue(all(not p["running"] and p["now"]["sent"] is None for p in runtime.api.playbacks.values()))
        raw = memory_request(farbspiel, SimpleNamespace(v3_runtime=runtime), "GET", "/api/status")
        self.assertIn(b"X-Lightycon-Library-Durable: true\r\n", raw)

    def test_fractional_foreign_and_shutdown_end_times_remain_durable(self):
        # Decimal halfway values can lie above or below the binary midpoint.
        # Control wall time independently of the adapter's monotonic clock.
        cases = ((1800704628.49265, 1800704628.4926),
                 (1800704628.49255, 1800704628.4926),
                 (1800000000.1234567, 1800000000.1235))
        for reason in ("foreign", "shutdown"):
            for wall, expected in cases:
                with self.subTest(reason=reason, wall=wall):
                    self.files = Files()
                    self.addCleanup(self.files.close)
                    self.assertFalse((self.files.state / "settings.json").exists())
                    self.clock = ManualClock(wall=wall, mono=37)
                    runtime, adapter, mqtt = self.pendant_runtime()
                    try:
                        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
                        runtime.paint("pendant")
                        if reason == "foreign":
                            mqtt.clients[-1].message(adapter._binding.topics[0] + "/set", b"OFF")
                            runtime.process_events()
                        else:
                            runtime.close()
                        public = runtime.api.status()["last_end"]
                        self.assertEqual(public, dict(at=expected, reason=reason, look="none"))
                        self.assertEqual(runtime.api.playbacks["pendant"]["last_end"]["at"], wall)
                        runtime.close()
                        snapshot = json.loads((self.files.state / "settings.json").read_text())
                        self.assertEqual(snapshot["last_end"], public)
                        self.assertFalse(runtime.library.failure_streak)
                    finally:
                        runtime.close()

    def test_library_selection_stop_rounds_decimal_ties_in_status_and_snapshot(self):
        for wall, expected in ((1800704628.49265, 1800704628.4926),
                               (1800704628.49255, 1800704628.4926)):
            with self.subTest(wall=wall):
                self.files = Files()
                self.addCleanup(self.files.close)
                self.clock = ManualClock(wall=wall, mono=37)
                runtime, _, _ = self.pendant_runtime()
                try:
                    self.assertEqual(self.post(runtime, "/api/start")[0], 200)
                    code, status = self.post(runtime, "/api/scenes/hide", id="rainbow", expect=0)
                    self.assertEqual(code, 200, status)
                    expected_end = dict(at=expected, reason="user", look="none")
                    self.assertFalse(status["running"])
                    self.assertEqual(status["last_end"], expected_end)
                    self.assertEqual(runtime.api.status()["last_end"], expected_end)
                    snapshot = json.loads((self.files.state / "settings.json").read_text())
                    self.assertEqual(snapshot["last_end"], expected_end)
                    self.assertFalse(runtime.library.failure_streak)
                finally:
                    runtime.close()

    def test_house_and_member_publish_identical_started_at_at_decimal_ties(self):
        for wall, expected in ((1800704628.49265, 1800704628.4926),
                               (1800704628.49255, 1800704628.4926)):
            with self.subTest(wall=wall):
                self.files = Files()
                self.addCleanup(self.files.close)
                self.clock = ManualClock(wall=wall, mono=37)
                runtime, _, _ = self.pendant_runtime()
                try:
                    self.assertEqual(self.post(runtime, "/api/lights/participation",
                                               light="pendant", enabled=True)[0], 200)
                    code, reply = self.post(runtime, "/api/house/start", program="rainbow")
                    self.assertEqual(code, 200, reply)
                    self.assertTrue(reply["status"]["running"])
                    self.assertEqual(reply["status"]["started_at"], expected)
                    raw = memory_request(farbspiel, SimpleNamespace(v3_runtime=runtime),
                                         "GET", "/api/house/status")
                    house_status = json.loads(raw.split(b"\r\n\r\n", 1)[1])
                    status = runtime.api.status()
                    member = status["lights"][0]["playback"]
                    self.assertTrue(member["running"])
                    self.assertEqual(house_status["started_at"], expected)
                    self.assertEqual(house_status["started_at"], member["started_at"])
                    self.assertEqual(status["started_at"], expected)
                    self.assertEqual(runtime.api.house.started_at, wall)
                    self.assertEqual(runtime.api.playbacks["pendant"]["started_at"], wall)
                finally:
                    runtime.close()

    def test_due_timer_is_captured_before_library_repair_without_io_and_look_is_fenced(self):
        runtime, adapter, mqtt = self.pendant_runtime()
        self.assertEqual(self.post(runtime, "/api/settings", duration=1, end="off")[0], 200)
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        runtime.paint("pendant")
        before = len(mqtt.clients[-1].calls)
        self.clock.advance(60)
        with runtime.api.lock:
            captured = runtime.api._runtime_capture()
        self.assertEqual(captured["pendant"]["last_end"]["reason"], "timer")
        self.assertFalse(captured["pendant"]["running"])
        self.assertEqual(len(mqtt.clients[-1].calls), before)
        self.assertTrue(runtime.library.save_background()[0])
        self.assertEqual(self.post(runtime, "/api/scenes/hide", id="rainbow", expect=0)[0], 200)
        self.assertEqual(runtime.api.status()["last_end"]["reason"], "timer")
        snapshot = json.loads((self.files.state / "settings.json").read_text())
        self.assertEqual(snapshot["last_end"]["reason"], "timer")
        # The selection repair invalidates any queued old timer look.
        runtime.paint("pendant")
        self.assertEqual(len(mqtt.clients[-1].calls), before)

    def test_native_pendant_library_stop_does_not_project_an_old_adapter_receipt(self):
        runtime, adapter, mqtt = self.pendant_runtime()
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        runtime.paint("pendant")
        self.assertIsNotNone(adapter.pendant_snapshot()["sent"])
        before = len(mqtt.clients[-1].calls)
        code, result = self.post(runtime, "/api/scenes/hide", id="rainbow", expect=0)
        self.assertEqual(code, 200)
        self.assertFalse(result["running"])
        self.assertIsNone(result["now"]["sent"])
        self.assertEqual(result, runtime.api.status())
        self.assertEqual(len(mqtt.clients[-1].calls), before)

    def test_explicit_memory_library_is_non_durable_and_preview_does_not_bind_it(self):
        library = v3.api_v3.MemoryLibrary(v3.factory_catalogue(farbspiel, self.clock().wall))
        with patch.object(library, "bind", wraps=library.bind) as bind:
            runtime = self.runtime(library_factory=lambda directory: library)
        self.assertEqual(bind.call_count, 1)
        self.assertFalse(runtime.library_durable)
        raw = memory_request(farbspiel, SimpleNamespace(v3_runtime=runtime), "GET", "/api/status")
        self.assertIn(b"X-Lightycon-Library-Durable: false\r\n", raw)

    def test_real_pendant_native_payloads_intervals_and_still_generation(self):
        runtime, adapter, mqtt = self.pendant_runtime()
        self.assertEqual(self.post(runtime, "/api/settings", offset=117, transition=43,
                                   direction="reverse", plays="pingpong")[0], 200)
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        intent = deepcopy(runtime.api.intents["pendant"])
        settings = runtime.api.play_settings("pendant")
        programs = {settings.program: intent["recipe"]}
        expected = farbspiel.step_payloads(asdict(settings), 0, programs)
        runtime.paint("pendant")
        self.assertEqual([body for topic, body, _ in mqtt.clients[-1].calls], list(expected.values()))
        self.assertEqual(runtime.next_frame["pendant"], self.clock().mono + max(1, farbspiel.step_delay(asdict(settings), 0, programs)))
        status = runtime.api.status()
        self.assertEqual(status["now"]["sent"], adapter.pendant_snapshot()["sent"])
        self.assertEqual(status["lights"][0]["playback"]["now"]["sent"], status["now"]["sent"])
        self.assertEqual(status["lamps"], adapter.pendant_snapshot()["lamps"])
        before = len(mqtt.clients[-1].calls)
        runtime.paint("pendant")
        self.assertEqual(len(mqtt.clients[-1].calls), before)
        self.clock.advance(1)
        self.assertEqual(self.post(runtime, "/api/settings", program="relax")[0], 200)
        runtime.paint("pendant")
        self.assertEqual(runtime.next_frame["pendant"], float("inf"))
        before = len(mqtt.clients[-1].calls)
        self.clock.advance(1)
        runtime.paint("pendant")
        self.assertEqual(len(mqtt.clients[-1].calls), before)
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        runtime.paint("pendant")
        self.assertEqual(len(mqtt.clients[-1].calls), before + 2)

    def test_real_pendant_pauses_disconnect_and_offline_then_repaints_without_foreign_end(self):
        runtime, adapter, mqtt = self.pendant_runtime()
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        runtime.paint("pendant")
        client = mqtt.clients[-1]
        before = len(client.calls)
        client.lose()
        runtime.inspect("pendant")
        runtime.paint("pendant")
        self.assertTrue(runtime.api.playbacks["pendant"]["running"])
        self.assertIsNone(runtime.api.playbacks["pendant"]["last_end"])
        self.assertEqual(len(client.calls), before)
        self.assertIsNone(runtime.api.status()["now"]["sent"])
        self.clock.advance(1)
        client.connect()
        runtime.paint("pendant")
        self.assertEqual(len(client.calls), before + 2)
        self.assertTrue(all(p["state"] == "ON" for _, p, _ in client.calls[-2:]))
        client.message(adapter._binding.topics[0] + "/availability", b"offline")
        runtime.inspect("pendant")
        runtime.paint("pendant")
        self.assertTrue(runtime.api.playbacks["pendant"]["running"])
        self.assertEqual(len(client.calls), before + 2)
        client.message(adapter._binding.topics[0] + "/availability", b"online")
        self.clock.advance(5)
        self.assertIsNone(adapter.refresh("health", context=DispatchContext(self.clock().mono + 3, lambda: True)).error)
        runtime.paint("pendant")
        self.assertEqual(len(client.calls), before + 4)

    def test_real_pendant_foreign_and_uncertainty_never_send_compensating_off_or_replay(self):
        runtime, adapter, mqtt = self.pendant_runtime()
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        runtime.paint("pendant")
        client = mqtt.clients[-1]
        before = len(client.calls)
        client.message(adapter._binding.topics[0] + "/set", b"OFF")
        runtime.process_events()
        self.clock.advance(2)
        runtime.paint("pendant")
        playback = runtime.api.playbacks["pendant"]
        self.assertEqual(playback["last_end"]["reason"], "foreign")
        self.assertEqual(playback["last_end"]["look"], "none")
        self.assertEqual(len(client.calls), before)
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        receipt = Receipt(published=False)
        def expire():
            receipt.hook = lambda: None
            self.clock.advance(3)
        receipt.hook = expire
        client.script = [receipt]
        runtime.paint("pendant")
        self.assertIsNotNone(adapter.snapshot().quarantine)
        self.assertFalse(playback["running"])
        before = len(client.calls)
        self.clock.advance(100)
        runtime.paint("pendant")
        self.assertEqual(len(client.calls), before)
        self.assertIsNone(runtime.api.status()["now"]["sent"])

    def test_real_pendant_bare_on_debounces_last_arrival_and_corrects_only_named_lamp(self):
        runtime, adapter, mqtt = self.pendant_runtime()
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        runtime.paint("pendant")
        client = mqtt.clients[-1]
        before = len(client.calls)
        client.message(adapter._binding.topics[0] + "/set", b"ON")
        playback = runtime.api.playbacks["pendant"]
        self.assertFalse(playback["running"])
        self.assertEqual(playback["last_end"]["reason"], "foreign")
        self.assertEqual(playback["last_end"]["look"], "none")
        self.clock.advance(.6)
        runtime.paint("pendant")
        self.assertEqual(len(client.calls), before)
        client.message(adapter._binding.topics[1] + "/set/state", b"OFF")
        self.clock.advance(.69)
        runtime.paint("pendant")
        self.assertEqual(len(client.calls), before)
        self.clock.advance(.02)
        runtime.paint("pendant")
        self.assertEqual(client.calls[before:], [(adapter._binding.topics[0] + "/set",
            dict(color_temp=427, transition=2), dict(qos=0, retain=False))])
        self.assertIsNone(runtime.api.status()["now"]["sent"])
        self.clock.advance(5)
        runtime.paint("pendant")
        self.assertEqual(len(client.calls), before + 1)
        self.assertIsNone(runtime.pendant_foreign)

    def _assert_pendant_foreign_correction(self, payload, suffix="", *, corrected=True):
        runtime, adapter, mqtt = self.pendant_runtime()
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        runtime.paint("pendant")
        client = mqtt.clients[-1]
        before = len(client.calls)
        client.message(adapter._binding.topics[0] + "/set" + suffix, payload)
        runtime.process_events()
        self.clock.advance(.71)
        runtime.paint("pendant")
        expected = [(adapter._binding.topics[0] + "/set", dict(color_temp=427, transition=2),
                     dict(qos=0, retain=False))] if corrected else []
        self.assertEqual(client.calls[before:], expected)
        playback = runtime.api.playbacks["pendant"]
        self.assertFalse(playback["running"])
        self.assertEqual(playback["last_end"]["reason"], "foreign")
        self.assertEqual(playback["last_end"]["look"], "none")
        self.assertIsNone(runtime.pendant_foreign)
        self.clock.advance(5)
        runtime.paint("pendant")
        self.assertEqual(client.calls[before:], expected)

    def test_real_pendant_dimmed_on_receives_v2_warm_correction(self):
        self._assert_pendant_foreign_correction(dict(state="ON", brightness=40))

    def test_real_pendant_brightness_without_state_receives_v2_warm_correction(self):
        self._assert_pendant_foreign_correction(dict(brightness=40))

    def test_real_pendant_brightness_topic_receives_v2_warm_correction(self):
        self._assert_pendant_foreign_correction(b"40", "/brightness")

    def test_real_pendant_brightness_percent_on_receives_v2_warm_correction(self):
        self._assert_pendant_foreign_correction(dict(state="ON", brightness_percent=30))

    def test_real_pendant_command_without_state_or_colour_receives_v2_warm_correction(self):
        self._assert_pendant_foreign_correction(dict(transition=2))

    def test_real_pendant_zero_brightness_on_is_not_corrected(self):
        self._assert_pendant_foreign_correction(dict(state="ON", brightness=0), corrected=False)

    def test_real_pendant_zero_brightness_without_state_is_not_corrected(self):
        self._assert_pendant_foreign_correction(dict(brightness=0), corrected=False)

    def test_real_pendant_zero_brightness_topic_is_not_corrected(self):
        self._assert_pendant_foreign_correction(b"0", "/brightness", corrected=False)

    def test_real_pendant_initial_toggle_is_off_and_not_corrected(self):
        self._assert_pendant_foreign_correction(b"TOGGLE", corrected=False)

    def test_real_pendant_coloured_on_is_never_corrected_even_after_bare_on(self):
        runtime, adapter, mqtt = self.pendant_runtime()
        client = mqtt.clients[-1]
        cases = [("", dict(state="ON", **{key: 1})) for key in farbspiel.COLOUR_KEYS]
        cases += [("", {key: 1}) for key in farbspiel.COLOUR_KEYS]
        cases += [("/brightness_move", b"10"), ("/color_temp", b"350"),
                  ("", b"{invalid"), ("", b"x" * 100000)]
        for suffix, value in cases:
            with self.subTest(suffix=suffix, value=value if isinstance(value, dict) else "bounded-input"):
                self.clock.advance(1.1)
                if self.clock().mono - adapter._last_refresh >= 5:
                    result = adapter.refresh("health", context=DispatchContext(self.clock().mono + 3, lambda: True))
                    self.assertIsNone(result.error)
                self.assertEqual(self.post(runtime, "/api/start")[0], 200)
                runtime.paint("pendant")
                before = len(client.calls)
                client.message(adapter._binding.topics[0] + "/set" + suffix, value)
                client.message(adapter._binding.topics[0] + "/set/state", b"ON")
                runtime.process_events()
                self.clock.advance(.71)
                runtime.paint("pendant")
                self.assertEqual(len(client.calls), before)
                self.assertFalse(runtime.api.playbacks["pendant"]["running"])
                self.assertIsNone(runtime.pendant_foreign)

    def test_real_pendant_coalesces_two_lamps_last_state_toggle_in_one_correction_cycle(self):
        runtime, adapter, mqtt = self.pendant_runtime()
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        runtime.paint("pendant")
        client = mqtt.clients[-1]
        before = len(client.calls)
        for index in range(100):
            client.message(adapter._binding.topics[index % 2] + "/set/state", b"OFF")
        client.message(adapter._binding.topics[0] + "/set/state", b"TOGGLE")
        client.message(adapter._binding.topics[1] + "/set/state", b"ON")
        self.assertEqual(set(runtime.pendant_foreign.lamps), {"up", "down"})
        self.assertEqual(len(runtime.pendant_foreign.lamps), 2)
        runtime.process_events()
        self.clock.advance(.71)
        correction_at = self.clock().mono
        handoffs = []
        client.on_publish_hook = lambda: handoffs.append(self.clock().mono)
        with patch.object(adapter, "correct_bare_on", wraps=adapter.correct_bare_on) as correct:
            runtime.paint("pendant")
        self.assertEqual(correct.call_count, 1)
        self.assertEqual(correct.call_args.args, (("up", "down"),))
        self.assertEqual(client.calls[before:], [(topic + "/set", dict(color_temp=427, transition=2),
            dict(qos=0, retain=False)) for topic in adapter._binding.topics])
        self.assertEqual(handoffs, [correction_at, correction_at])
        self.assertIsNone(runtime.pendant_foreign)
        runtime.paint("pendant")
        self.clock.advance(1)
        runtime.paint("pendant")
        self.assertEqual(len(client.calls), before + 2)

    def test_real_pendant_pair_correction_waits_exactly_point_seven_from_last_command(self):
        runtime, adapter, mqtt = self.pendant_runtime()
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        runtime.paint("pendant")
        client = mqtt.clients[-1]
        before = len(client.calls)
        client.message(adapter._binding.topics[0] + "/set", dict(state="ON", brightness=40))
        first_due = runtime.pendant_foreign.due
        self.clock.advance(.6)
        client.message(adapter._binding.topics[1] + "/set", dict(transition=2))
        last_arrival = self.clock().mono
        due = runtime.pendant_foreign.due
        self.assertEqual(due, last_arrival + .7)
        self.clock.now = first_due
        runtime.paint("pendant")
        self.assertEqual(len(client.calls), before)
        self.clock.now = due - .001
        runtime.paint("pendant")
        self.assertEqual(len(client.calls), before)
        self.clock.now = due
        runtime.paint("pendant")
        self.assertEqual(client.calls[before:], [(topic + "/set", dict(color_temp=427, transition=2),
            dict(qos=0, retain=False)) for topic in adapter._binding.topics])
        self.assertIsNone(runtime.pendant_foreign)

    def test_real_pendant_idle_or_retained_on_cannot_open_a_correction_window(self):
        runtime, adapter, mqtt = self.pendant_runtime()
        client = mqtt.clients[-1]
        client.message(adapter._binding.topics[0] + "/set", b"ON")
        self.clock.advance(1)
        runtime.process_events()
        runtime.paint("pendant")
        self.assertEqual(client.calls, [])
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        runtime.paint("pendant")
        before = len(client.calls)
        client.message(adapter._binding.topics[0] + "/set", b"ON", retain=True)
        self.clock.advance(.71)
        runtime.process_events()
        runtime.paint("pendant")
        self.assertEqual(len(client.calls), before)
        self.assertTrue(runtime.api.playbacks["pendant"]["running"])
        self.assertIsNone(runtime.pendant_foreign)

    def test_real_pendant_colour_summary_is_per_lamp_and_shutdown_discards_pending_on(self):
        runtime, adapter, mqtt = self.pendant_runtime()
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        runtime.paint("pendant")
        client = mqtt.clients[-1]
        before = len(client.calls)
        client.message(adapter._binding.topics[0] + "/set", b"ON")
        client.message(adapter._binding.topics[1] + "/set", dict(state="ON", color_temp=350))
        client.message(adapter._binding.topics[1] + "/set", b"ON")
        runtime.process_events()
        self.clock.advance(.71)
        runtime.paint("pendant")
        self.assertEqual(client.calls[before:], [(adapter._binding.topics[0] + "/set",
            dict(color_temp=427, transition=2), dict(qos=0, retain=False))])
        self.clock.advance(1.1)
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        runtime.paint("pendant")
        client.message(adapter._binding.topics[1] + "/set", b"ON")
        self.assertIsNotNone(runtime.pendant_foreign)
        before = len(client.calls)
        runtime.close()
        self.clock.advance(5)
        runtime.paint("pendant")
        self.assertIsNone(runtime.pendant_foreign)
        self.assertEqual(len(client.calls), before)

    def test_real_pendant_new_start_cancel_and_disconnect_fence_pending_correction(self):
        runtime, adapter, mqtt = self.pendant_runtime()
        client = mqtt.clients[-1]
        for action in ("start", "cancel", "disconnect"):
            with self.subTest(action=action):
                self.clock.advance(1.1)
                self.assertEqual(self.post(runtime, "/api/start")[0], 200)
                runtime.paint("pendant")
                client.message(adapter._binding.topics[0] + "/set", b"ON")
                runtime.process_events()
                if action == "start":
                    self.assertEqual(self.post(runtime, "/api/start")[0], 200)
                    runtime.paint("pendant")
                elif action == "cancel":
                    adapter.cancel()
                else:
                    client.lose()
                    client.connect()
                before = len(client.calls)
                self.clock.advance(.71)
                runtime.paint("pendant")
                self.assertEqual(len(client.calls), before)
                self.assertIsNone(runtime.pendant_foreign)

    def test_real_pendant_coloured_command_racing_correction_admission_fences_dispatch(self):
        runtime, adapter, mqtt = self.pendant_runtime()
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        runtime.paint("pendant")
        client = mqtt.clients[-1]
        client.message(adapter._binding.topics[0] + "/set", b"ON")
        runtime.process_events()
        before = len(client.calls)
        self.clock.advance(.71)
        original = adapter.correct_bare_on
        def race(lamp, *, context):
            client.message(adapter._binding.topics[0] + "/set", dict(state="ON", color_temp=350))
            return original(lamp, context=context)
        with patch.object(adapter, "correct_bare_on", side_effect=race):
            runtime.paint("pendant")
        self.assertEqual(len(client.calls), before)
        self.assertIsNone(runtime.pendant_foreign)

    def test_real_pendant_uncertain_correction_and_shutdown_never_replay(self):
        runtime, adapter, mqtt = self.pendant_runtime()
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        runtime.paint("pendant")
        client = mqtt.clients[-1]
        client.message(adapter._binding.topics[0] + "/set", b"ON")
        runtime.process_events()
        self.clock.advance(.71)
        receipt = Receipt(published=False)
        def expire():
            receipt.hook = lambda: None
            self.clock.advance(3)
        receipt.hook = expire
        client.script = [receipt]
        before = len(client.calls)
        runtime.paint("pendant")
        self.assertEqual(len(client.calls), before + 1)
        self.assertEqual(client.calls[-1][1], dict(color_temp=427, transition=2))
        self.assertIsNotNone(adapter.snapshot().quarantine)
        self.assertIsNone(runtime.pendant_foreign)
        self.clock.advance(100)
        runtime.paint("pendant")
        runtime.close()
        runtime.paint("pendant")
        self.assertEqual(len(client.calls), before + 1)
        self.assertEqual(runtime.api.playbacks["pendant"]["last_end"]["reason"], "foreign")

    def test_real_pendant_unexpected_correction_failure_discards_both_lamps(self):
        runtime, adapter, mqtt = self.pendant_runtime()
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        runtime.paint("pendant")
        client = mqtt.clients[-1]
        for topic in adapter._binding.topics:
            client.message(topic + "/set", b"ON")
        runtime.process_events()
        before = len(client.calls)
        self.clock.advance(.71)
        with patch.object(adapter, "correct_bare_on", side_effect=RuntimeError("fixture")):
            with self.assertRaises(RuntimeError):
                runtime.paint("pendant")
        self.assertIsNone(runtime.pendant_foreign)
        self.clock.advance(5)
        runtime.paint("pendant")
        self.assertEqual(len(client.calls), before)

    def test_required_pendant_missing_duplicate_and_bad_seam_refuse_activation(self):
        for rows in ([light("strip", "wled")], [light(listed=True), light(listed=True)]):
            self.files.value["lights"] = rows
            with self.assertRaises(v3.ConfigurationError):
                self.files.config()
            self.assertEqual(list(self.files.state.iterdir()), [])
        self.files.value["lights"] = [light()]
        with patch.dict(v3.OPTIONAL_ADAPTERS, {"pendant": "deliberately_absent_runtime_adapter"}):
            with self.assertRaises(v3.ConfigurationError):
                self.runtime()
        self.assertFalse((self.files.state / "lights").exists())

    def test_generic_strict_sky_seam_needs_no_runtime_constructor_change(self):
        self.files.value["lights"] = [light(listed=True), light("sky", "lametric-sky", index=2)]
        calls = []
        def build(row, *, clock, on_foreign):
            calls.append(row)
            adapter = ModuleAdapter(row.public.adapter, clock)
            adapter.set_on_foreign(on_foreign)
            return adapter
        original = v3.importlib.import_module
        def module(name):
            return SimpleNamespace(build_runtime_adapter=build) if name == "service.adapters.lametric_sky" else original(name)
        with patch.object(v3.importlib, "import_module", module):
            runtime = self.runtime()
        self.assertEqual(len(calls), 1)
        runtime.scheduler.work("sky")
        self.assertEqual(runtime.registry.get("sky").adapter.context.deadline, self.clock().mono + 3)
        self.assertEqual(runtime.scheduler.errors, 0)

    def hue_runtime(self, *, authority=True, model=None):
        model = model or HueBridgeFake(self.clock)
        model.clock = self.clock
        second = model.add_disjoint_area()
        recovery = self.files.root / "hue-recovery"
        recovery.mkdir(mode=0o700, exist_ok=True)
        source = self.files.root / "hue-authority"
        if authority:
            source.write_text(json.dumps(dict(application_key="synthetic-fixture", client_key=model._synthetic_client)))
            source.chmod(0o600)
        first, other = light("area", "hue", index=2), light("area-two", "hue", index=3)
        for row, binding in ((first, model.binding), (other, second)):
            row.update(endpoint=deepcopy(first["endpoint"]), options=dict(bridge_id=HueTLSFake.bridge_id,
                bridge_mac=HueTLSFake.bridge_mac, binding=asdict(binding), recovery_directory=str(recovery)))
            row["devices"] = [dict(mac=HueTLSFake.bridge_mac)]
        other["credential_file"] = str(source)  # intentionally omitted on first area
        listed = light(listed=True)
        listed["devices"][0] = dict(mac="02:00:00:00:10:01")
        self.files.value["lights"] = [listed, first, other]
        def request(transport, method, path, body=None, *, timeout=2, application_key=None, **kwargs):
            if method != "POST" and application_key is None and transport._key() is None:
                raise hue.AdapterError("not-paired")
            return model.request(method, path, body, timeout=timeout, application_key=application_key)
        with patch.object(hue.HueHTTPS, "request", request):
            runtime = self.runtime()
        for entry in runtime.registry:
            if entry.config.adapter.adapter == "hue":
                entry.adapter.bridge._wait = self.clock.advance
        return runtime, model, source, request

    def test_actual_hue_seam_shares_bridge_custody_and_survives_area_removal(self):
        runtime, model, source, request = self.hue_runtime()
        first, second = (runtime.registry.get(lid).adapter for lid in ("area", "area-two"))
        self.assertIs(type(first), hue.HueAdapter)
        self.assertIs(first.bridge, second.bridge)
        self.assertIs(first.clock, self.clock)
        self.assertEqual(model.calls, [])
        owner = first.config.credential_owner
        custody = first.bridge._store
        self.assertEqual(custody.owner, owner)
        self.assertEqual(custody.destination.parent.parent, self.files.state / "controllers")
        self.assertEqual(len(runtime.hue_jobs), 1)
        self.assertEqual(first.bridge._transport._key(), "synthetic-fixture")
        from service.adapters.hue_dtls import OpenSSL
        with patch.object(hue.HueHTTPS, "request", request), patch.object(OpenSSL, "load", return_value=None):
            result = first.refresh("health", context=DispatchContext(self.clock().mono + 3, lambda: True))
            self.assertIsNone(result.error)
            result = first.refresh("layout", context=DispatchContext(self.clock().mono + 3, lambda: True))
            self.assertIsNone(result.error)
        self.assertEqual(first.truth().state, "ready")
        self.assertFalse(first.bridge.stream_supported)
        self.assertEqual(self.post(runtime, "/api/start", light="area"), (400, dict(error="unsupported")))
        self.assertEqual(model.commands, [])
        runtime.close()
        self.files.value["lights"].pop(1)
        source.write_text("invalid replacement must never supersede custody")
        with patch.object(hue.HueHTTPS, "request", request):
            runtime = self.runtime()
        survivor = runtime.registry.get("area-two").adapter
        self.assertIs(type(survivor), hue.HueAdapter)
        self.assertEqual(survivor.bridge._store.destination, custody.destination)
        self.assertEqual(survivor.bridge._transport._key(), "synthetic-fixture")

    def test_actual_hue_pairing_uses_one_original_job_and_shared_durable_store(self):
        runtime, model, source, request = self.hue_runtime(authority=False)
        first, second = (runtime.registry.get(lid).adapter for lid in ("area", "area-two"))
        self.assertEqual(self.post(runtime, "/api/pairing/start", light="area")[0], 202)
        job = first.bridge._job
        deadline = self.clock().mono + 30
        self.clock.advance(5)
        self.assertEqual(self.post(runtime, "/api/pairing/start", light="area-two")[0], 202)
        self.assertIs(second.bridge._job, job)
        self.assertEqual(job.deadline, deadline)
        model.button = True
        with patch.object(hue.HueHTTPS, "request", request):
            next(iter(runtime.hue_jobs.values())).guard_due = self.clock().mono + 100
            runtime.scheduler.due.update({("area", s): self.clock().mono + 100
                                           for s in ("health", "current", "layout", "effect-list")})
            runtime.scheduler.work("area")
        self.assertIsNone(first.bridge._job)
        self.assertTrue(second.pairing_status())
        self.assertFalse(source.exists())
        self.assertEqual(first.bridge._store.destination.stat().st_mode & 0o777, 0o600)
        self.assertEqual(len([c for c in model.calls if c.kind == "pair"]), 1)

    def test_hue_guard_is_one_per_bridge_per_second_with_original_context(self):
        runtime, model, _, request = self.hue_runtime()
        first = runtime.registry.get("area").adapter
        job = next(iter(runtime.hue_jobs.values()))
        original = self.clock().mono + 3
        with patch.object(hue.HueHTTPS, "request", request), \
             patch.object(first.bridge, "_read_areas", wraps=first.bridge._read_areas) as read:
            runtime.scheduler.work("area")
            self.assertEqual(read.call_count, 1)
            self.assertEqual(read.call_args.args[0], original)
            self.assertEqual(first.bridge._guard_at, self.clock().mono)
            self.assertFalse(job.guard(DispatchContext(original, lambda: True)))
            self.assertEqual(read.call_count, 1)
            self.clock.advance(1)
            self.assertTrue(job.guard(DispatchContext(original, lambda: True)))
            self.assertEqual(read.call_count, 2)
        self.assertEqual(model.commands, [])

    def test_hue_event_worker_is_single_and_shutdown_wakes_its_reader(self):
        entered, release = threading.Event(), threading.Event()
        class Connection:
            def _request_abort(inner):
                release.set()
        def events(transport, *, timeout=2, application_key=None):
            self.assertEqual(application_key, "synthetic-fixture")
            transport._connection(timeout)
            entered.set()
            if not release.wait(2):
                raise AssertionError("event worker watchdog")
            yield "synthetic-event", []
        with patch.object(hue.HueHTTPS, "_connection", return_value=Connection()), \
             patch.object(hue.HueHTTPS, "events", events):
            runtime, model, _, request = self.hue_runtime()
            job = next(iter(runtime.hue_jobs.values()))
            self.addCleanup(release.set)
            job.start()
            self.assertTrue(entered.wait(1))
            before = time.monotonic()
            with patch.object(hue.HueHTTPS, "request", request):
                runtime.close()
            self.assertLess(time.monotonic() - before, 1)
        self.assertTrue(release.is_set())
        self.assertFalse(job.thread.is_alive())
        self.assertEqual(runtime.shutdown_errors, 0)
        self.assertEqual(model.commands, [])

    def test_hue_options_and_shared_identity_conflicts_refuse_before_state(self):
        runtime, _, _, _ = self.hue_runtime()
        runtime.close()
        original = deepcopy(self.files.value)
        # Use a fresh state root so each refusal also proves no startup writes.
        state = self.files.root / "fresh-state"
        state.mkdir(mode=0o700)
        self.files.state = state
        self.files.environ[v3.STATE] = str(state)
        for key, value in (("bridge_id", "bad"), ("bridge_mac", "02:00:00:00:00:09"),
                           ("recovery_directory", "relative"), ("binding", {})):
            self.files.value = deepcopy(original)
            self.files.value["lights"][1]["options"][key] = value
            with self.assertRaises(v3.ConfigurationError):
                self.files.config()
            self.assertEqual(list(state.iterdir()), [])
        self.files.value = deepcopy(original)
        self.files.value["lights"][2]["endpoint"]["port"] += 1
        with self.assertRaises(v3.ConfigurationError):
            self.files.config()
        self.assertEqual(list(state.iterdir()), [])
        self.files.value = deepcopy(original)
        self.files.value["lights"][1]["devices"] = [dict(mac="02:00:00:00:00:09")]
        with self.assertRaises(v3.ConfigurationError):
            self.files.config()
        self.assertEqual(list(state.iterdir()), [])
        self.files.value = deepcopy(original)
        self.files.value["lights"][2]["options"]["binding"] = deepcopy(
            self.files.value["lights"][1]["options"]["binding"])
        with self.assertRaises(v3.ConfigurationError):
            self.files.config()
        self.assertEqual(list(state.iterdir()), [])

    def test_hue_explicit_start_flag_is_forwarded_for_a_new_generation(self):
        runtime, model, _, request = self.hue_runtime()
        adapter = runtime.registry.get("area").adapter
        adapter.bridge._stream = model  # reviewed in-memory codec fixture only
        with patch.object(hue.HueHTTPS, "request", request):
            context = lambda: DispatchContext(self.clock().mono + 3, lambda: True)
            self.assertIsNone(adapter.refresh("health", context=context()).error)
            self.assertIsNone(adapter.refresh("layout", context=context()).error)
            self.assertEqual(self.post(runtime, "/api/start", light="area")[0], 200)
            with patch.object(adapter, "apply_colours", wraps=adapter.apply_colours) as apply:
                # Preserve the signature used by runtime dispatch introspection.
                apply.__signature__ = inspect.signature(hue.HueAdapter.apply_colours)
                runtime.paint("area")
                self.assertTrue(apply.call_args.kwargs["start"])
        self.assertTrue(runtime.api.playbacks["area"]["running"])
        self.assertTrue(model.frames)

    def test_hue_foreign_takeover_during_release_returns_409_syncing(self):
        from test_hue_stream import ClipModel, CommissionedStream, CodecModel
        runtime, model, _, request = self.hue_runtime(model=ClipModel())
        adapter = runtime.registry.get("area").adapter
        adapter.bridge._stream = CommissionedStream(adapter.bridge, adapter.bridge._transport, CodecModel())
        context = lambda: DispatchContext(self.clock().mono + 3, lambda: True)
        with patch.object(hue.HueHTTPS, "request", request):
            self.assertIsNone(adapter.refresh("health", context=context()).error)
            self.assertIsNone(adapter.refresh("layout", context=context()).error)
            self.assertEqual(self.post(runtime, "/api/scenes/target", id="rainbow", light="area",
                                      target={"source": "self"})[0], 200)
            self.assertEqual(self.post(runtime, "/api/start", light="area")[0], 200)
            runtime.paint("area")
            self.assertEqual(self.post(runtime, "/api/stop", light="area", look="off")[0], 200)
            self.assertTrue(adapter.bridge._stream.releasing(adapter.binding))
            model.external()
            model.event(adapter.bridge, model.area())
            self.assertEqual(self.post(runtime, "/api/start", light="area"), (409, dict(error="syncing")))
            self.assertEqual(adapter.bridge._stream._looks, {})
            self.assertEqual(model.commands, [])
            self.assertEqual(model.actions, ["start"])

    def test_house_hue_guard_snapshot_is_passive_and_expires(self):
        from service.adapters.hue_dtls import OpenSSL
        runtime, model, _, request = self.hue_runtime()
        adapter = runtime.registry.get("area").adapter
        self.assertIsNone(runtime.house_guard("area", at=self.clock()))
        with patch.object(hue.HueHTTPS, "request", request), patch.object(OpenSSL, "load", return_value=None):
            self.assertIsNone(adapter.refresh("health",
                context=DispatchContext(self.clock().mono + 3, lambda: True)).error)
        before = len(model.calls)
        observed = runtime.house_guard("area", at=self.clock())
        self.assertIsNone(observed.reason)
        self.assertEqual(observed.route, "direct")
        self.clock.advance(2)
        self.assertEqual(runtime.house_guard("area", at=self.clock()).at, observed.at)
        self.clock.advance(.0001)
        self.assertEqual(runtime.house_guard("area", at=self.clock()).reason, "sync-unknown")
        self.assertEqual(len(model.calls), before)
        model.external()
        model.event(adapter.bridge, model.area())
        self.assertEqual(runtime.house_guard("area", at=self.clock()).reason, "syncing")
        adapter.bridge.event_lost()
        self.assertIsNone(runtime.house_guard("area", at=self.clock()))

    def test_hue_release_start_refuses_at_http_dispatch_without_status_change(self):
        from test_hue_stream import ClipModel, CommissionedStream, CodecModel
        runtime, model, _, request = self.hue_runtime(model=ClipModel())
        adapter = runtime.registry.get("area").adapter
        codec = CodecModel()
        adapter.bridge._stream = CommissionedStream(adapter.bridge, adapter.bridge._transport, codec)
        context = lambda: DispatchContext(self.clock().mono + 3, lambda: True)
        with patch.object(hue.HueHTTPS, "request", request):
            self.assertIsNone(adapter.refresh("health", context=context()).error)
            self.assertIsNone(adapter.refresh("layout", context=context()).error)
            self.assertEqual(self.post(runtime, "/api/scenes/target", id="rainbow", light="area",
                                      target={"source": "self"})[0], 200)
            self.assertEqual(self.post(runtime, "/api/start", light="area")[0], 200)
            runtime.paint("area")
            self.assertTrue(codec.clients)
            code, status = self.post(runtime, "/api/stop", light="area", look="default")
            self.assertEqual(code, 200, status)
            last_end = deepcopy(runtime.api.playbacks["area"]["last_end"])
            self.assertEqual(last_end["look"], "default")
            self.assertEqual(model.commands, [])
            before = deepcopy(runtime.api.status())
            self.assertEqual(self.post(runtime, "/api/start", light="area"),
                             (503, dict(error="sync-unknown")))
            self.assertEqual(runtime.api.status(), before)
            self.assertEqual(model.actions, ["start"])
            self.assertEqual(adapter.bridge._stream._looks, {})
            # A later explicit Stop replaces the cancelled pending look.
            self.assertEqual(self.post(runtime, "/api/stop", light="area", look="off")[0], 200)
            last_end = deepcopy(runtime.api.playbacks["area"]["last_end"])
            model.idle()
            self.assertIsNone(adapter.refresh("health", context=context()).error)
            self.assertEqual(runtime.api.playbacks["area"]["last_end"], last_end)
            self.assertFalse(runtime.api.playbacks["area"]["running"])
            self.assertEqual(len(model.commands), len(adapter.binding.elements))
            self.assertTrue(all(c.fields["dynamics"] == dict(duration=2000) for c in model.commands))
            self.assertEqual(model.actions, ["start"])
            public = json.dumps(runtime.api.status())
            self.assertNotIn(adapter.bridge._stream._identity, public)

    def test_house_scene_streams_real_dtls_with_explicit_modeled_claim_proof(self):
        from service.adapters.hue_dtls import OpenSSL, encode_frame, rgb16
        from service.adapters.hue_stream import HueEntertainment
        from test_hue_dtls import AREA, dtls_server, receive
        from test_hue_stream import ClipModel, CommissionedStream
        if OpenSSL.load() is None:
            self.skipTest("OpenSSL 3 shared libraries unavailable for house-scene DTLS gate")
        with dtls_server(self) as (process, port):
            runtime, model, _, request = self.hue_runtime(model=ClipModel())
            adapter = runtime.registry.get("area").adapter
            self.assertIsNone(adapter.bridge._stream._library)  # construction did no library I/O
            with patch.object(hue.HueHTTPS, "request", request):
                context = lambda: DispatchContext(self.clock().mono + 3, lambda: True)
                self.assertIsNone(adapter.refresh("health", context=context()).error)
                self.assertIsNone(adapter.refresh("layout", context=context()).error)
                self.assertIsInstance(adapter.bridge._stream, HueEntertainment)
                self.assertFalse(adapter.bridge.stream_supported)
                # Only this synthetic fixture opens the commissioning gate.
                adapter.bridge._stream = CommissionedStream(adapter.bridge, adapter.bridge._transport,
                    OpenSSL.load(), port=port)
                self.assertEqual(self.post(runtime, "/api/scenes/target", id="rainbow", light="area",
                    target={"source": "self"})[0], 200)
                self.assertEqual(self.post(runtime, "/api/lights/participation", light="area", enabled=True)[0], 200)
                code, status = self.post(runtime, "/api/house/start", program="rainbow")
                self.assertEqual(code, 200, status)
                runtime.paint("area")
                self.assertTrue(runtime.api.playbacks["area"]["running"])
                sent = adapter.read_frame()["frame"]
                self.assertIsNotNone(sent)
                samples = sent["samples"]
                inverse = {local: wire for wire, local in model.binding.channels}
                expected = encode_frame(AREA, 0, tuple((inverse[int(s["point"].split(":")[1])],
                    rgb16(s["colour"], sent["sent"]["brightness"])) for s in samples))
                receive(self, process, expected)
                self.assertEqual(model.actions, ["start"])
                self.assertEqual(model.commands, [])
                # Payload-free status/captures do not reveal transport identity.
                public = json.dumps(runtime.api.status())
                self.assertNotIn(model._synthetic_client, public)
                self.assertNotIn(adapter.bridge._stream._identity, public)
                runtime.close()


if __name__ == "__main__":
    unittest.main()
