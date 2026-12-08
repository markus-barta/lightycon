"""Commissioning rehearsal through the production v3 HTTP/runtime/storage seams.

Every transport is an in-process device fake. Socket creation and DNS are
forbidden for the entire rehearsal, including construction and shutdown.
"""

from copy import deepcopy
from dataclasses import asdict
import io
import json
import logging
import os
import re
import stat
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from service import farbspiel, v3_runtime as v3
from service.adapters import hue, lametric_sky as sky, nanoleaf, pendant
from service.adapters.base import DispatchContext
from fakes.hue_bridge_fake import HueBridgeFake, HueTLSFake
from fakes.lametric_sky_fake import SkyFake
from fakes.nanoleaf_fake import NanoleafFake
from test_adapter_pendant import Fixture, profile
from test_v3_runtime import Clock, Files, light
from test_v3_runtime_http import memory_request


class HueLinkWindowFake(HueBridgeFake):
    """Keep the rehearsal's link-button window independent of the Pair job."""

    @property
    def button(self):
        return self.clock().mono < self._button_until

    @button.setter
    def button(self, pressed):
        self._button_until = self.clock().mono + 30 if pressed else float("-inf")


class PairingDayTests(unittest.TestCase):
    def setUp(self):
        self.files, self.clock = Files(), Clock()
        self.addCleanup(self.files.close)
        self.clock.now = 37
        self.counter, self.responses = 0, []
        self.output = io.StringIO()
        handler = logging.StreamHandler(self.output)
        logger = logging.getLogger("service")
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        self.hue = HueLinkWindowFake(self.clock, authorized=False)
        self.canvas = NanoleafFake(self.clock, authorized=False)
        self.sky = SkyFake(self.clock)
        self.mqtt_fixture = Fixture(self, clock=self.clock)
        recovery = self.files.root / "pendant-recovery.json"
        recovery.write_text("{}")
        recovery.chmod(0o600)
        self.pendant_recovery = recovery
        pendant_row = light()
        pendant_row.update(devices=[ref.public() for ref in self.mqtt_fixture.binding.devices],
            credential_file=str(self.mqtt_fixture.authority), house_enabled=True,
            options=dict(pendant_topics=list(self.mqtt_fixture.binding.topics),
                         pendant_recovery_file=str(recovery), pendant_recovery_profile=asdict(profile())))
        bridge_recovery = self.files.root / "bridge-recovery"
        bridge_recovery.mkdir(mode=0o700)
        area = light("area", "hue", index=2)
        area.update(devices=[dict(mac=HueTLSFake.bridge_mac)], house_enabled=True,
            options=dict(bridge_id=HueTLSFake.bridge_id, bridge_mac=HueTLSFake.bridge_mac,
                         binding=asdict(self.hue.binding), recovery_directory=str(bridge_recovery)))
        canvas = light("canvas", "nanoleaf", index=3)
        canvas.update(house_enabled=True, options=dict(panels=[11, 12], verified_canvas=True,
                                                      orientation_confirmed=True))
        self.sky_key = self.files.root / "owner-authority"
        sky_row = light("sky", "lametric-sky", index=4)
        sky_row.update(house_enabled=True, credential_file=str(self.sky_key))
        self.files.value["lights"] = [pendant_row, area, canvas, sky_row,
            light("panels-listed", "nanoleaf", listed=True, index=5),
            light("strip-listed", "wled", listed=True, index=6)]

        def hue_request(transport, method, path, body=None, *, timeout=2, application_key=None, **kwargs):
            if method != "POST" and application_key is None:
                application_key = transport._key()
                if application_key is None:
                    raise hue.AdapterError("not-paired")
            return self.hue.request(method, path, body, timeout=timeout, application_key=application_key)

        for target, name, options in (
            (hue.HueHTTPS, "request", dict(new=hue_request)),
            (nanoleaf, "SocketHTTPTransport", dict(return_value=self.canvas)),
            (sky, "HTTPSTransport", dict(return_value=self.sky)),
        ):
            self.enterContext(patch.object(target, name, **options))
        for name in ("socket", "create_connection", "getaddrinfo"):
            self.enterContext(patch("socket." + name, side_effect=AssertionError("fake-only network boundary")))

    def runtime(self):
        runtime = v3.Runtime(self.files.config(), producer=farbspiel, clock=self.clock)
        self.addCleanup(runtime.close)
        mqtt_adapter = runtime.registry.get("pendant").adapter
        mqtt_adapter._mqtt_module = self.mqtt_fixture.mqtt
        # The MQTT fake checks the actual private pre-send journal.
        class Marker:
            @property
            def value(inner):
                return json.loads(self.pendant_recovery.read_text())
        self.mqtt_fixture.mqtt.store = Marker()
        area = runtime.registry.get("area").adapter
        area.bridge._wait = self.clock.advance
        runtime.registry.get("canvas").adapter._lane.wait = self.clock.advance
        sky_adapter = runtime.registry.get("sky").adapter
        sky_adapter._budget.sleep = self.clock.advance
        return runtime

    def request(self, runtime, method, path, **body):
        self.counter += 1
        raw = memory_request(farbspiel, SimpleNamespace(v3_runtime=runtime), method, path,
                             dict(contract_version=3, **body) if method == "POST" else None,
                             operation=self.counter if method == "POST" else None)
        self.responses.append(raw)
        head, value = raw.split(b"\r\n\r\n", 1)
        self.assertIn(b"Cache-Control: no-store\r\n", head + b"\r\n")
        self.assertIn(b"X-Content-Type-Options: nosniff\r\n", head + b"\r\n")
        return int(head.split()[1]), json.loads(value)

    def pair(self, runtime, lid):
        return self.request(runtime, "POST", "/api/pairing/start", light=lid)

    def status(self, runtime, lid):
        code, result = self.request(runtime, "GET", "/api/status")
        self.assertEqual(code, 200)
        return next(row for row in result["lights"] if row["id"] == lid)

    def pairing_tick(self, runtime, lid):
        if lid == "area":
            # Select the actual runtime's pairing surface deterministically;
            # ordinary guard/health jobs have independent coverage.
            now = self.clock().mono
            runtime.hue_jobs[runtime.registry.get(lid).adapter.config.credential_owner].guard_due = now + 1
            runtime.scheduler.due.update({(lid, surface): now + 1 for surface in
                                          ("health", "current", "layout", "effect-list")})
        runtime.scheduler.work(lid)
        self.assertEqual(runtime.scheduler.errors, 0)

    def authority_path(self, runtime, lid):
        adapter = runtime.registry.get(lid).adapter
        return (adapter.bridge._store.destination if lid == "area" else
                adapter._store.destination if lid == "canvas" else
                self.sky_key if lid == "sky" else self.mqtt_fixture.authority)

    def refresh(self, runtime, lid, *surfaces):
        adapter = runtime.registry.get(lid).adapter
        for surface in surfaces or ("health", "layout"):
            self.clock.advance(5 if surface == "health" else 1)
            result = adapter.refresh(surface, context=DispatchContext(self.clock().mono + 3, lambda: True))
            self.assertIsNone(result.error, (lid, surface, result.error))

    def guard(self, runtime):
        owner = runtime.registry.get("area").adapter.config.credential_owner
        job = runtime.hue_jobs[owner]
        self.clock.advance(max(0, job.guard_due - self.clock().mono))
        self.assertTrue(job.guard(DispatchContext(self.clock().mono + 3, lambda: True)))

    def command_count(self, lid):
        return (len(self.hue.commands) if lid == "area" else len(self.canvas.commands) if lid == "canvas"
                else len([c for c in self.sky.commands if c.operation.startswith("write-")]) if lid == "sky"
                else sum(len(client.calls) for client in self.mqtt_fixture.mqtt.clients))

    def look(self, runtime, lid):
        self.refresh(runtime, lid)
        self.assertEqual(self.status(runtime, lid)["state"], "ready")
        self.clock.advance(1)
        before = self.command_count(lid)
        self.assertEqual(self.request(runtime, "POST", "/api/stop", light=lid, look="default")[0], 200)
        self.assertGreater(self.command_count(lid), before)

    def assert_private(self, path):
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.stat().st_uid, os.getuid())
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(path.stat().st_nlink, 1)
        self.assertFalse(path.is_symlink())

    def provision_sky(self):
        # Only the synthetic owner acts here; no API credential input exists.
        self.sky_key.write_bytes(b"TEST-ONLY-PUBLIC-SYNTHETIC-DEVICE-KEY\n")
        self.sky_key.chmod(0o600)

    def assert_public_surfaces(self, runtime):
        for path in ("/api/status", "/api/house/status", "/api/scenes/rainbow/targets"):
            self.assertEqual(self.request(runtime, "GET", path)[0], 200)
        for lid in ("area", "canvas", "sky"):
            for suffix in ("layout", "effects", "frame"):
                self.assertEqual(self.request(runtime, "GET", f"/api/lights/{lid}/{suffix}")[0], 200)
        public = b"".join(self.responses) + self.output.getvalue().encode()
        public += repr((self.hue.events, self.hue.calls, self.hue.commands,
                        self.canvas.commands, self.canvas.requests, self.sky.commands)).encode()
        markers = (self.hue._synthetic_app.encode(), self.hue._synthetic_client.encode(),
                   self.canvas._credential, b"TEST-ONLY-PUBLIC-SYNTHETIC-DEVICE-KEY",
                   b"synthetic-fixture-user", b"synthetic-fixture-secret")
        for marker in markers:
            self.assertFalse(marker in public, "authority reached a public surface")
        self.assertFalse(str(self.files.root).encode() in public, "private path reached a public surface")
        # Only custody files can contain synthetic authority, never snapshots,
        # recovery journals or bindings. No failed-save scratch may remain.
        credential_paths = {self.authority_path(runtime, lid) for lid in ("area", "canvas", "sky", "pendant")}
        for path in self.files.state.rglob("*"):
            # Atomic settings replacements can remove their scratch file
            # between enumeration and read. Check the final files here; the
            # separate assertion below still requires no leftover scratch.
            if not path.name.startswith(".pending-") and path.is_file() and path not in credential_paths:
                try:
                    raw = path.read_bytes()
                except FileNotFoundError:
                    if not re.fullmatch(r"\.settings-v3-(?:backup-)?[a-f0-9]{32}", path.name):
                        raise  # a missing final file is still a failure
                    continue
                for marker in markers:
                    self.assertFalse(marker in raw, "authority reached non-credential state")
        self.assertEqual(list(self.files.state.rglob(".pending-*")), [])

    def button_success(self, runtime, lid):
        initial = self.status(runtime, lid)
        self.assertEqual((initial["state"], initial["connection"]["blocked"]),
                         ("offline", "sync-unknown") if lid == "area" else ("unpaired", "not-paired"))
        self.assertEqual(self.pair(runtime, lid), (202, dict(contract_version=3, paired=False)))
        self.pairing_tick(runtime, lid)
        self.assertFalse(self.status(runtime, lid)["paired"])
        self.assertFalse(self.authority_path(runtime, lid).exists())
        self.clock.advance(2)
        if lid == "area":
            self.hue.button = True
        else:
            self.canvas.button()
        self.pairing_tick(runtime, lid)
        self.assertTrue(self.status(runtime, lid)["paired"])
        self.assertEqual(self.command_count(lid), 0)
        path = self.authority_path(runtime, lid)
        self.assert_private(path)
        before = path.stat()
        polls = (len([c for c in self.hue.calls if c.kind == "pair"]), self.canvas.auth_requests)
        self.assertEqual(self.pair(runtime, lid), (200, dict(contract_version=3, paired=True)))
        self.assertEqual((path.stat().st_ino, path.stat().st_mtime_ns), (before.st_ino, before.st_mtime_ns))
        self.assertEqual((len([c for c in self.hue.calls if c.kind == "pair"]), self.canvas.auth_requests), polls)

    def test_all_pairing_day_kinds_construct_without_device_io(self):
        runtime = self.runtime()
        for lid, adapter_type in (("pendant", pendant.PendantAdapter), ("area", hue.HueAdapter),
                                  ("canvas", nanoleaf.NanoleafAdapter), ("sky", sky.LaMetricSkyAdapter)):
            self.assertIs(type(runtime.registry.get(lid).adapter), adapter_type)
            self.assertIs(runtime.registry.get(lid).adapter.clock, self.clock)
        self.assertEqual(self.hue.calls, [])
        self.assertEqual(self.canvas.auth_requests, 0)
        self.assertEqual(self.sky.commands, [])
        self.assertEqual(self.mqtt_fixture.mqtt.clients, [])

    def test_hue_button_custody_restart_idempotence_and_look(self):
        self.button_lifecycle("area")

    def test_canvas_button_custody_restart_idempotence_and_look(self):
        self.button_lifecycle("canvas")

    def test_hue_button_first_pair_after_five_seconds(self):
        self.button_first_success("area", 5)

    def test_hue_button_first_pair_after_fifteen_seconds(self):
        self.button_first_success("area", 15)

    def test_hue_button_first_pair_after_twenty_seconds(self):
        self.button_first_success("area", 20)

    def test_canvas_button_first_pair_after_five_seconds(self):
        self.button_first_success("canvas", 5)

    def test_canvas_button_first_pair_after_fifteen_seconds(self):
        self.button_first_success("canvas", 15)

    def test_canvas_button_first_pair_after_twenty_seconds(self):
        self.button_first_success("canvas", 20)

    def button_order_runtime(self, lid):
        self.clock.now = 0
        if lid == "area":
            row = next(row for row in self.files.value["lights"] if row["id"] == lid)
            del row["options"]["binding"]
        runtime = self.runtime()
        self.assertIs(type(runtime.registry.get(lid).adapter),
                      hue.HueBridgeOnlyAdapter if lid == "area" else nanoleaf.NanoleafAdapter)
        return runtime

    def press_button(self, lid):
        if lid == "area":
            self.hue.button = True
        else:
            self.canvas.button()

    def pairing_deadline(self, runtime, lid):
        adapter = runtime.registry.get(lid).adapter
        job = adapter.bridge._job if lid == "area" else adapter._job
        return None if job is None else job.deadline if lid == "area" else job[0]

    def pairing_attempts(self, lid):
        return (sum(call.kind == "pair" for call in self.hue.calls) if lid == "area" else
                self.canvas.auth_requests)

    def assert_saved_pairing(self, runtime, lid, deadline):
        self.assertTrue(self.status(runtime, lid)["paired"])
        self.assertLess(self.clock().mono, deadline)
        self.assertIsNone(self.pairing_deadline(runtime, lid))
        path = self.authority_path(runtime, lid)
        self.assert_private(path)
        if lid == "area":
            self.assertTrue(json.loads(path.read_bytes()) == dict(
                application_key=self.hue._synthetic_app, client_key=self.hue._synthetic_client),
                "custody must save both issued Hue keys")
        else:
            self.assertTrue(path.read_bytes() == self.canvas._credential,
                            "custody must save the issued Canvas token")
        self.assertEqual(self.command_count(lid), 0)
        self.assertEqual(runtime.scheduler.errors, 0)
        self.assert_public_surfaces(runtime)

    def button_first_success(self, lid, delay):
        runtime = self.button_order_runtime(lid)
        self.press_button(lid)  # t=0; the device window ends at t=30.
        self.clock.advance(delay)
        self.assertEqual(self.pair(runtime, lid), (202, dict(contract_version=3, paired=False)))
        deadline = delay + 30  # The job window begins at the first 202.
        self.assertEqual(self.pairing_deadline(runtime, lid), deadline)
        self.assertFalse(self.status(runtime, lid)["paired"])
        self.assertFalse(self.authority_path(runtime, lid).exists())
        self.assertEqual(self.pairing_attempts(lid), 0)
        self.clock.advance(2)
        runtime.scheduler.work(lid)
        self.assertEqual(self.pairing_attempts(lid), 1)
        self.assert_saved_pairing(runtime, lid, deadline)

    def test_hue_expired_button_first_window_and_fresh_button_retry(self):
        self.button_first_expired("area")

    def test_canvas_expired_button_first_window_and_fresh_button_retry(self):
        self.button_first_expired("canvas")

    def button_first_expired(self, lid):
        runtime = self.button_order_runtime(lid)
        self.press_button(lid)
        self.clock.advance(35)
        self.assertEqual(self.pair(runtime, lid), (202, dict(contract_version=3, paired=False)))
        self.assertEqual(self.pairing_deadline(runtime, lid), 65)
        for second in range(35, 65):
            with self.subTest(second=second):
                self.clock.now = second
                runtime.scheduler.work(lid)
                self.assertEqual(self.pairing_attempts(lid), (second - 35) // 2 + 1)
                self.assertEqual(self.pairing_deadline(runtime, lid), 65)
                self.assertFalse(self.status(runtime, lid)["paired"])
                self.assertFalse(self.authority_path(runtime, lid).exists())
        self.clock.now = 65
        runtime.scheduler.work(lid)
        self.assertIsNone(self.pairing_deadline(runtime, lid))
        self.assertFalse(self.status(runtime, lid)["paired"])
        self.assertFalse(self.authority_path(runtime, lid).exists())
        self.assertEqual(self.pairing_attempts(lid), 15)
        self.clock.advance(2)
        runtime.scheduler.work(lid)
        self.assertEqual(self.pairing_attempts(lid), 15)
        self.press_button(lid)
        self.assertEqual(self.pair(runtime, lid), (202, dict(contract_version=3, paired=False)))
        deadline = self.clock().mono + 30
        self.assertEqual(self.pairing_deadline(runtime, lid), deadline)
        self.clock.advance(2)
        runtime.scheduler.work(lid)
        self.assertEqual(self.pairing_attempts(lid), 16)
        self.assert_saved_pairing(runtime, lid, deadline)

    def button_lifecycle(self, lid):
        runtime = self.runtime()
        revision = runtime.library.view()["library_revision"]
        self.button_success(runtime, lid)
        self.look(runtime, lid)
        if lid == "area":
            self.assertFalse(runtime.registry.get(lid).adapter.capabilities().spatial)
            self.assertEqual(self.request(runtime, "POST", "/api/start", light=lid),
                             (400, dict(error="unsupported")))
            self.assertEqual(self.hue.frames, [])
        path = self.authority_path(runtime, lid)
        before = path.stat()
        self.assert_public_surfaces(runtime)
        runtime.close()
        runtime = self.runtime()
        self.assertFalse(any(p["running"] for p in runtime.api.playbacks.values()))
        self.refresh(runtime, lid)
        self.assertTrue(self.status(runtime, lid)["paired"])
        self.assertEqual(self.authority_path(runtime, lid), path)
        self.assertEqual((path.stat().st_ino, path.stat().st_mtime_ns), (before.st_ino, before.st_mtime_ns))
        self.assertEqual(runtime.library.view()["library_revision"], revision)
        self.assertEqual(self.pair(runtime, lid), (200, dict(contract_version=3, paired=True)))
        self.look(runtime, lid)
        self.assert_public_surfaces(runtime)

    def test_sky_file_appears_direct_validation_restart_and_no_pairing_job(self):
        runtime = self.runtime()
        self.assertEqual(self.status(runtime, "sky")["state"], "needs-secret")
        self.assertEqual(self.status(runtime, "sky")["capabilities"]["pairing"], "owner-secret")
        self.assertEqual(self.pair(runtime, "sky"), (503, dict(error="needs-secret")))
        self.assertEqual(self.sky.commands, [])
        self.provision_sky()
        self.clock.advance(5)
        self.assertEqual(self.pair(runtime, "sky"), (200, dict(contract_version=3, paired=True)))
        self.assertTrue(self.status(runtime, "sky")["paired"])
        before = list(self.sky.commands)
        self.assertEqual(self.pair(runtime, "sky"), (200, dict(contract_version=3, paired=True)))
        self.assertEqual(self.sky.commands, before)
        self.assert_private(self.sky_key)
        self.look(runtime, "sky")
        self.clock.advance(1)  # let the previous request's controller slot drain
        self.assertEqual(self.request(runtime, "POST", "/api/stop", light="sky", look="off")[0], 200)
        self.assert_public_surfaces(runtime)
        runtime.close()
        runtime = self.runtime()
        self.assertEqual(self.pair(runtime, "sky"), (200, dict(contract_version=3, paired=True)))
        self.look(runtime, "sky")
        self.assert_public_surfaces(runtime)

    def test_pendant_existing_authority_has_no_pairing_job_or_mutation(self):
        runtime = self.runtime()
        path = self.authority_path(runtime, "pendant")
        before = path.stat()
        self.assertEqual(self.pair(runtime, "pendant"), (200, dict(contract_version=3, paired=True)))
        self.assertEqual(self.status(runtime, "pendant")["capabilities"]["pairing"], "none")
        self.assertEqual(self.command_count("pendant"), 0)
        self.assertEqual(self.pair(runtime, "pendant"), (200, dict(contract_version=3, paired=True)))
        self.look(runtime, "pendant")
        self.assert_private(path)
        runtime.close()
        runtime = self.runtime()
        self.assertEqual(self.pair(runtime, "pendant"), (200, dict(contract_version=3, paired=True)))
        self.look(runtime, "pendant")
        self.assertEqual((path.stat().st_ino, path.stat().st_mtime_ns), (before.st_ino, before.st_mtime_ns))
        self.assert_public_surfaces(runtime)

    def test_hue_wrong_button_expiry_and_explicit_retry(self):
        self.button_timeout("area")

    def test_canvas_wrong_button_expiry_and_explicit_retry(self):
        self.button_timeout("canvas")

    def button_timeout(self, lid):
        runtime = self.runtime()
        adapter = runtime.registry.get(lid).adapter
        self.assertEqual(self.pair(runtime, lid), (202, dict(contract_version=3, paired=False)))
        deadline = adapter.bridge._job.deadline if lid == "area" else adapter._job[0]
        # A press on the other controller cannot satisfy this job.
        if lid == "area":
            self.canvas.button()
        else:
            self.hue.button = True
        self.pairing_tick(runtime, lid)
        self.assertFalse(self.status(runtime, lid)["paired"])
        self.clock.now = deadline - .125
        self.assertEqual(self.pair(runtime, lid), (202, dict(contract_version=3, paired=False)))
        self.assertEqual(adapter.bridge._job.deadline if lid == "area" else adapter._job[0], deadline)
        polls = (len([c for c in self.hue.calls if c.kind == "pair"]), self.canvas.auth_requests)
        self.clock.now = deadline
        if lid == "area":
            self.hue.button = True
        else:
            self.canvas.button()
        self.pairing_tick(runtime, lid)
        self.assertIsNone(adapter.bridge._job if lid == "area" else adapter._job)
        self.assertFalse(self.status(runtime, lid)["paired"])
        self.assertFalse(self.authority_path(runtime, lid).exists())
        self.assertEqual((len([c for c in self.hue.calls if c.kind == "pair"]), self.canvas.auth_requests), polls)
        self.assertEqual(self.pair(runtime, lid), (202, dict(contract_version=3, paired=False)))
        self.clock.advance(2)
        self.pairing_tick(runtime, lid)
        self.assertTrue(self.status(runtime, lid)["paired"])
        self.assert_private(self.authority_path(runtime, lid))
        self.assert_public_surfaces(runtime)

    def test_pending_jobs_are_canceled_on_service_restart_without_automatic_pairing(self):
        runtime = self.runtime()
        for lid in ("area", "canvas"):
            self.assertEqual(self.pair(runtime, lid)[0], 202)
        runtime.close()
        self.hue.button = True
        self.canvas.button()
        runtime = self.runtime()
        for lid in ("area", "canvas"):
            self.pairing_tick(runtime, lid)
            self.assertFalse(self.status(runtime, lid)["paired"])
            self.assertFalse(self.authority_path(runtime, lid).exists())
        self.assertEqual(len([c for c in self.hue.calls if c.kind == "pair"]), 0)
        self.assertEqual(self.canvas.auth_requests, 0)

    def test_new_generation_cancels_both_button_jobs_before_key_creation(self):
        runtime = self.runtime()
        for lid in ("area", "canvas"):
            self.assertEqual(self.pair(runtime, lid)[0], 202)
            # A12 rejects brightness until an active paired route supports it;
            # another valid settings generation still cancels the pending job.
            self.assertEqual(self.request(runtime, "POST", "/api/settings", light=lid, brightness=31),
                             (400, {"error": "unsupported"}))
            self.assertIsNotNone(self.pairing_deadline(runtime, lid))
            self.assertEqual(self.request(runtime, "POST", "/api/settings", light=lid, offset=31)[0], 200)
        self.hue.button = True
        self.canvas.button()
        for lid in ("area", "canvas"):
            self.pairing_tick(runtime, lid)
            self.assertFalse(self.status(runtime, lid)["paired"])
            self.assertFalse(self.authority_path(runtime, lid).exists())
        self.assertEqual(len([c for c in self.hue.calls if c.kind == "pair"]), 0)
        self.assertEqual(self.canvas.auth_requests, 0)

    def test_hue_house_guard_is_passive_and_expires_at_its_original_time(self):
        runtime = self.runtime()
        self.button_success(runtime, "area")
        self.refresh(runtime, "area")
        self.guard(runtime)
        adapter = runtime.registry.get("area").adapter
        calls = len(self.hue.calls)
        observation = runtime.house_guard("area", at=self.clock())
        self.assertTrue(observation.ordered)
        self.assertIsNone(observation.reason)
        self.clock.advance(1)
        self.assertEqual(runtime.house_guard("area", at=self.clock()), observation)
        self.clock.now = observation.at.mono + 2.001
        stale = runtime.house_guard("area", at=self.clock())
        self.assertEqual(stale.at, observation.at)
        self.assertFalse(stale.ordered)
        self.assertEqual(stale.reason, "sync-unknown")
        self.assertEqual(len(self.hue.calls), calls)
        self.assertEqual(adapter.truth().connection["blocked"], "sync-unknown")

    def test_bridge_only_pairing_and_house_start_keep_live_pendant_rendering(self):
        area_row = next(row for row in self.files.value["lights"] if row["id"] == "area")
        del area_row["options"]["binding"]
        runtime = self.runtime()
        area = runtime.registry.get("area").adapter
        live = runtime.registry.get("pendant").adapter
        self.assertIs(type(area), hue.HueBridgeOnlyAdapter)
        self.assertIs(type(live), pendant.PendantAdapter)
        self.assertFalse(live.config.listed_only)
        self.assertEqual(self.pair(runtime, "area"), (202, dict(contract_version=3, paired=False)))
        self.pairing_tick(runtime, "area")
        self.clock.advance(2)
        self.hue.button = True
        self.pairing_tick(runtime, "area")
        paired = self.status(runtime, "area")
        self.assertEqual((paired["state"], paired["connection"]["blocked"], paired["paired"]),
                         ("unsupported", "unsupported", True))
        self.assert_private(self.authority_path(runtime, "area"))
        self.assertEqual(self.pair(runtime, "pendant"), (200, dict(contract_version=3, paired=True)))
        self.refresh(runtime, "pendant")
        self.assertEqual(self.status(runtime, "pendant")["state"], "ready")
        self.assertEqual(self.request(runtime, "POST", "/api/scenes/targets", id="rainbow", expect=0,
            targets={lid: dict(source="self") for lid in ("pendant", "area")})[0], 200)
        before = self.command_count("pendant")
        self.clock.advance(1)
        code, result = self.request(runtime, "POST", "/api/house/start", program="rainbow", expect=1,
                                    exclude=["canvas", "sky"])
        self.assertEqual(code, 200)
        by_id = {row["light"]: row for row in result["results"]}
        self.assertEqual(by_id["pendant"], dict(light="pendant", outcome="accepted", reason=None))
        self.assertEqual(by_id["area"], dict(light="area", outcome="refused", reason="unsupported"))
        self.assertTrue(result["status"]["running"])
        for _ in range(4):
            self.clock.advance(1)
            for lid in ("pendant", "area"):
                runtime.scheduler.work(lid)
        pendant_status = self.status(runtime, "pendant")
        self.assertTrue(pendant_status["playback"]["running"])
        self.assertIsNotNone(pendant_status["playback"]["now"]["sent"])
        self.assertGreater(self.command_count("pendant"), before)
        self.assertTrue(any(topic.endswith("/set") for client in self.mqtt_fixture.mqtt.clients
                            for topic, _, _ in client.calls))
        self.assertFalse(self.status(runtime, "area")["playback"]["running"])
        self.assertEqual(runtime.scheduler.errors, 0)
        self.assertEqual(self.hue.commands, [])
        self.assertEqual(self.hue.frames, [])
        self.assertEqual(area.bridge._leases, {})
        self.assertEqual(area.bridge._adapters, [])
        self.assertEqual(os.listdir(area_row["options"]["recovery_directory"]), [])
        self.assertFalse((self.files.state / "lights/area/routes").exists())
        self.assert_public_surfaces(runtime)

    def test_house_start_refuses_hue_outside_streamer_without_device_writes(self):
        runtime = self.runtime()
        self.button_success(runtime, "area")
        adapter = runtime.registry.get("area").adapter
        adapter.bridge._stream = self.hue
        self.refresh(runtime, "area")
        self.assertEqual(self.request(runtime, "POST", "/api/scenes/targets", id="rainbow", expect=0,
                                      targets={lid: dict(source="self") for lid in ("pendant", "area")})[0], 200)
        # An idle bridge is eligible through the same house/guard wiring.
        self.guard(runtime)
        code, result = self.request(runtime, "POST", "/api/house/start", program="rainbow", expect=1,
                                    exclude=["pendant"])
        self.assertEqual(code, 200)
        self.assertEqual(next(row for row in result["results"] if row["light"] == "area"),
                         dict(light="area", outcome="accepted", reason=None))
        self.assertEqual(self.request(runtime, "POST", "/api/house/stop", look="default")[0], 200)
        self.hue.external(2)  # An overlapping area has an outside streamer.
        self.guard(runtime)
        self.assertEqual(runtime.house_guard("area", at=self.clock()).reason, "syncing")
        calls, commands, frames = len(self.hue.calls), len(self.hue.commands), len(self.hue.frames)
        code, result = self.request(runtime, "POST", "/api/house/start", program="rainbow", expect=1,
                                    exclude=["pendant"])
        self.assertEqual(code, 409)
        area = next(row for row in result["results"] if row["light"] == "area")
        self.assertEqual(area, dict(light="area", outcome="refused", reason="syncing"))
        self.assertFalse(result["status"]["running"])
        runtime.scheduler.work("area")
        self.assertFalse(self.status(runtime, "area")["playback"]["running"])
        self.assertEqual((len(self.hue.commands), len(self.hue.frames)), (commands, frames))
        self.assertTrue(all(call.kind == "read" for call in self.hue.calls[calls:]))
        self.assert_public_surfaces(runtime)

    def test_sky_pairing_refuses_busy_operation_and_releases_gate_after_validation(self):
        runtime = self.runtime()
        self.provision_sky()
        adapter = runtime.registry.get("sky").adapter
        before = adapter.observe()
        self.assertTrue(adapter._operation.acquire(blocking=False))
        try:
            self.assertEqual(self.pair(runtime, "sky"), (503, dict(error="deadline-exceeded")))
            self.assertEqual(self.sky.commands, [])
            self.assertEqual(adapter.observe(), before)
            self.assertNotIn("health", adapter._last_attempt)
        finally:
            adapter._operation.release()
        held, original = [], self.sky.run
        def validate(*args, **kwargs):
            held.append(adapter._operation.locked())
            return original(*args, **kwargs)
        with patch.object(self.sky, "run", validate):
            self.sky.fault = "unauthorized"
            self.assertEqual(self.pair(runtime, "sky"), (503, dict(error="needs-secret")))
            self.assertFalse(adapter._operation.locked())
            self.sky.fault = None
            self.assertEqual(self.pair(runtime, "sky"), (200, dict(contract_version=3, paired=True)))
        self.assertTrue(held and all(held))
        self.assertFalse(adapter._operation.locked())

    def test_canvas_pairing_caps_poll_and_validation_network_timeouts(self):
        self.canvas_pairing_timeouts(30)

    def test_canvas_pairing_network_timeouts_keep_the_original_job_deadline(self):
        self.canvas_pairing_timeouts(2)

    def test_canvas_pairing_post_mint_local_skip_ends_job_without_reminting(self):
        runtime = self.runtime()
        self.assertEqual(self.pair(runtime, "canvas")[0], 202)
        adapter = runtime.registry.get("canvas").adapter
        self.canvas.button()
        original_call, calls = adapter._lane.call, []
        def call(operation, **kwargs):
            calls.append(kwargs.get("observation"))
            if len(calls) == 2:  # Candidate validation after the successful mint.
                raise nanoleaf._LocalSkip("deadline-exceeded")
            return original_call(operation, **kwargs)
        with patch.object(adapter._lane, "call", side_effect=call):
            adapter.pairing_tick()
            self.assertEqual(self.canvas.auth_requests, 1)
            self.assertFalse(self.status(runtime, "canvas")["paired"])
            self.assertFalse(self.authority_path(runtime, "canvas").exists())
            ended = adapter._job is None
            self.clock.advance(2)
            adapter.pairing_tick()
        self.assertEqual(self.canvas.auth_requests, 1)
        self.assertEqual(len(calls), 2)
        self.assertTrue(ended)
        self.assertIsNone(adapter._job)
        self.assertFalse(self.status(runtime, "canvas")["paired"])
        self.assertFalse(self.authority_path(runtime, "canvas").exists())
        self.assertEqual(self.canvas.commands, [])
        self.assert_public_surfaces(runtime)

    def canvas_pairing_backoff(self, retry_after):
        runtime = self.runtime()
        self.assertEqual(self.pair(runtime, "canvas")[0], 202)
        adapter = runtime.registry.get("canvas").adapter
        deadline = adapter._job[0]
        with patch.object(self.canvas, "request", return_value=nanoleaf.HTTPReply(
                429, b"", retry_after, controller_response=True)) as request:
            adapter.pairing_tick()
        request.assert_called_once()
        self.assertEqual(adapter._job[0], deadline)
        self.clock.advance(2)
        adapter.pairing_tick()  # Backoff cannot fit inside this tick's 2.5s budget.
        self.assertEqual(self.canvas.auth_requests, 0)
        self.assertIsNotNone(adapter._job)
        self.assertEqual(adapter._job[0], deadline)
        self.assertFalse(self.status(runtime, "canvas")["paired"])
        self.assertFalse(self.authority_path(runtime, "canvas").exists())
        return runtime, adapter, deadline

    def test_canvas_pairing_retries_after_lane_backoff(self):
        runtime, adapter, deadline = self.canvas_pairing_backoff(7)
        self.canvas.button()
        self.clock.now = deadline - 23  # The original seven-second backoff is over.
        adapter.pairing_tick()
        self.assertTrue(self.status(runtime, "canvas")["paired"])
        self.assertIsNone(adapter._job)
        self.assertEqual(self.canvas.auth_requests, 1)
        self.assertEqual(self.canvas.commands, [])
        self.assert_private(self.authority_path(runtime, "canvas"))
        self.assert_public_surfaces(runtime)

    def test_canvas_pairing_lane_backoff_expires_at_original_deadline(self):
        runtime, adapter, deadline = self.canvas_pairing_backoff(60)
        self.clock.now = deadline - 2
        adapter.pairing_tick()
        self.assertIsNotNone(adapter._job)
        self.assertEqual(adapter._job[0], deadline)
        self.clock.now = deadline
        self.canvas.button()
        adapter.pairing_tick()
        self.assertIsNone(adapter._job)
        self.clock.advance(60)
        adapter.pairing_tick()
        self.assertFalse(self.status(runtime, "canvas")["paired"])
        self.assertFalse(self.authority_path(runtime, "canvas").exists())
        self.assertEqual(self.canvas.auth_requests, 0)
        self.assertEqual(self.canvas.commands, [])
        self.assert_public_surfaces(runtime)

    def canvas_pairing_timeouts(self, remaining):
        runtime = self.runtime()
        self.assertEqual(self.pair(runtime, "canvas")[0], 202)
        adapter = runtime.registry.get("canvas").adapter
        deadline = adapter._job[0]
        self.clock.now = deadline - remaining
        self.canvas.button()
        requests, original = [], self.canvas.request
        def request(method, resource, **kwargs):
            requests.append((method, resource, kwargs["timeout"], self.clock().mono))
            result = original(method, resource, **kwargs)
            self.clock.advance(.125)
            return result
        with patch.object(self.canvas, "request", request):
            adapter.pairing_tick()
        self.assertEqual([(method, resource) for method, resource, _, _ in requests],
                         [("POST", "/api/v1/new"), ("GET", "/state")])
        for method, resource, timeout, started in requests:
            with self.subTest(method=method, resource=resource):
                self.assertGreater(timeout, 0)
                self.assertLessEqual(timeout, min(2.5, deadline - started))
        self.assertTrue(self.status(runtime, "canvas")["paired"])

    def test_sky_late_write_notice_carries_the_interrupted_generation(self):
        runtime = self.runtime()
        adapter = runtime.registry.get("sky").adapter
        notices, legacy = [], []
        adapter.set_on_foreign(notices.append)
        adapter._end_foreign = legacy.append
        adapter._run_active = True
        generation = adapter.snapshot().generation
        self.assertTrue(adapter._operation.acquire(blocking=False))
        try:
            with adapter._recovery_lock:
                adapter._suspect(dict(target=dict(brightness=10, brightness_mode="manual")))
            self.assertEqual(notices, [])  # Delivery waits for the physical sequence.
            adapter.cancel()  # A newer generation must not relabel the old notice.
        finally:
            adapter._operation.release()
        self.assertEqual(notices, [generation])
        self.assertEqual(legacy, [])
        self.assertGreater(adapter.snapshot().generation, generation)
        self.assertFalse(adapter._run_active)

    def test_sky_rejection_and_transport_failure_retry_without_credential_mutation(self):
        runtime = self.runtime()
        self.provision_sky()
        metadata = self.sky_key.stat()
        self.sky.fault = "unauthorized"
        self.assertEqual(self.pair(runtime, "sky"), (503, dict(error="needs-secret")))
        self.assertEqual(self.status(runtime, "sky")["state"], "needs-secret")
        self.clock.advance(5)
        self.sky.fault = "before-send"
        self.assertEqual(self.pair(runtime, "sky"), (503, dict(error="device-unreachable")))
        self.assertFalse(self.status(runtime, "sky")["paired"])
        self.clock.advance(5)
        self.sky.fault = None
        self.assertEqual(self.pair(runtime, "sky"), (200, dict(contract_version=3, paired=True)))
        self.assertEqual((self.sky_key.stat().st_ino, self.sky_key.stat().st_mtime_ns),
                         (metadata.st_ino, metadata.st_mtime_ns))
        self.assertEqual(self.command_count("sky"), 0)
        self.assert_public_surfaces(runtime)

    def test_listed_only_pairing_refuses_before_work_and_body_cannot_supply_a_key(self):
        runtime = self.runtime()
        for lid in ("panels-listed", "strip-listed"):
            before = self.status(runtime, lid)
            self.assertEqual(self.pair(runtime, lid), (400, dict(error="listed-only")))
            self.assertEqual(self.status(runtime, lid), before)
            self.assertFalse((self.files.state / "lights" / lid).exists())
        self.assertEqual(self.canvas.auth_requests, 0)
        self.assertEqual(self.request(runtime, "POST", "/api/pairing/start", light="sky", key="synthetic-only"),
                         (400, dict(error="bad-request")))
        self.assertEqual(self.sky.commands, [])
        self.assert_public_surfaces(runtime)

    def test_expired_api_receipt_refuses_every_kind_before_pairing_work(self):
        runtime = self.runtime()
        handle = runtime.handle
        def expired(request):
            return handle(dict(request, received_at=self.clock().mono - 3) if request["method"] == "POST" else request)
        with patch.object(runtime, "handle", expired):
            for lid in ("area", "canvas", "sky", "pendant"):
                self.assertEqual(self.pair(runtime, lid), (503, dict(error="deadline-exceeded")))
                self.assertFalse(self.status(runtime, lid)["paired"])
        self.assertEqual(self.hue.calls, [])
        self.assertEqual(self.canvas.auth_requests, 0)
        self.assertEqual(self.sky.commands, [])
        self.assertEqual(self.mqtt_fixture.mqtt.clients, [])
        self.assertEqual(self.pair(runtime, "pendant"), (200, dict(contract_version=3, paired=True)))
        self.assert_public_surfaces(runtime)

    def test_sky_validation_deadline_cannot_publish_late_authority_and_retry_works(self):
        runtime = self.runtime()
        self.provision_sky()
        original = self.sky.run
        def late(*args, **kwargs):
            self.clock.advance(3)
            return original(*args, **kwargs)
        with patch.object(self.sky, "run", late):
            self.assertEqual(self.pair(runtime, "sky"), (503, dict(error="deadline-exceeded")))
        self.assertFalse(self.status(runtime, "sky")["paired"])
        self.clock.advance(5)
        self.assertEqual(self.pair(runtime, "sky"), (200, dict(contract_version=3, paired=True)))
        self.assert_public_surfaces(runtime)

    def test_pendant_missing_authority_refuses_and_explicit_retry_needs_no_button(self):
        runtime = self.runtime()
        authority = self.authority_path(runtime, "pendant")
        sealed = authority.with_name("sealed-test-only")
        authority.rename(sealed)
        self.assertEqual(self.pair(runtime, "pendant"), (503, dict(error="not-paired")))
        self.assertFalse(self.status(runtime, "pendant")["paired"])
        sealed.rename(authority)
        self.assertEqual(self.pair(runtime, "pendant"), (200, dict(contract_version=3, paired=True)))
        self.assertEqual(self.command_count("pendant"), 0)
        self.assert_public_surfaces(runtime)

    def test_hue_failed_directory_fsync_never_leaves_a_restartable_key(self):
        self.button_save_failure("area", "directory-fsync")

    def test_canvas_late_save_never_leaves_a_restartable_key(self):
        self.button_save_failure("canvas", "late")

    def button_save_failure(self, lid, stage):
        runtime = self.runtime()
        self.assertEqual(self.pair(runtime, lid)[0], 202)
        if lid == "area":
            self.hue.button = True
        else:
            self.canvas.button()
        original_save, original_sync = v3.CredentialCustody.__call__, os.fsync
        injected = []
        def save(custody, *args, **kwargs):
            def sync(fd):
                original_sync(fd)
                if stat.S_ISDIR(os.fstat(fd).st_mode) and not injected:
                    injected.append(True)
                    if stage == "late":
                        self.clock.now = kwargs["deadline"]
                    else:
                        raise OSError("synthetic persistence failure")
            with patch.object(v3.os, "fsync", sync):
                return original_save(custody, *args, **kwargs)
        with patch.object(v3.CredentialCustody, "__call__", save):
            self.pairing_tick(runtime, lid)
        self.assertTrue(injected)
        self.assertFalse(self.status(runtime, lid)["paired"])
        self.assertFalse(self.authority_path(runtime, lid).exists())
        runtime.close()
        runtime = self.runtime()
        if lid == "area":
            result = runtime.registry.get(lid).adapter.refresh("health",
                context=DispatchContext(self.clock().mono + 3, lambda: True))
            self.assertEqual(result.error, "not-paired")
        else:
            self.pairing_tick(runtime, lid)
        self.assertFalse(self.status(runtime, lid)["paired"])
        self.assertEqual(self.pair(runtime, lid)[0], 202)
        if lid == "canvas":
            self.canvas.button()
        self.clock.advance(2)
        self.pairing_tick(runtime, lid)
        self.assertTrue(self.status(runtime, lid)["paired"])
        self.assert_private(self.authority_path(runtime, lid))
        self.assert_public_surfaces(runtime)

    def test_ordered_pairing_day_rehearsal_house_frames_stop_and_opt_outs(self):
        runtime = self.runtime()
        # 1. Owner presses the bridge link button; 2. holds Canvas power.
        for lid in ("area", "canvas"):
            self.button_success(runtime, lid)
            self.look(runtime, lid)
        # 3. Owner seals a key separately; the reader has no key field/button.
        self.assertEqual(self.pair(runtime, "sky"), (503, dict(error="needs-secret")))
        self.provision_sky()
        self.clock.advance(5)
        self.assertEqual(self.pair(runtime, "sky"), (200, dict(contract_version=3, paired=True)))
        self.look(runtime, "sky")
        # 4. Pendant authority is already present; no physical action/mutation.
        before = self.command_count("pendant")
        self.assertEqual(self.pair(runtime, "pendant"), (200, dict(contract_version=3, paired=True)))
        self.assertEqual(self.command_count("pendant"), before)
        self.look(runtime, "pendant")

        # Only this in-process peer attests reviewed non-stealing claims/codecs.
        # The production runtime has no implicitly enabled DTLS stream transport.
        runtime.registry.get("area").adapter.bridge._stream = self.hue
        ids = [entry.config.adapter.light for entry in runtime.registry]
        code, result = self.request(runtime, "POST", "/api/scenes/targets", id="rainbow", expect=0,
                                    targets={lid: dict(source="self") for lid in ids})
        self.assertEqual(code, 200)
        self.assertEqual(result["library_revision"], 1)
        for lid in ("pendant", "canvas", "sky", "area"):
            self.refresh(runtime, lid)
        self.clock.advance(1)
        self.guard(runtime)
        counts = {lid: self.command_count(lid) for lid in ("pendant", "canvas", "sky", "area")}
        code, result = self.request(runtime, "POST", "/api/house/start", program="rainbow", expect=1)
        self.assertEqual(code, 200)
        self.assertEqual(result["results"], [dict(light=lid, outcome="skipped" if "listed" in lid else "accepted",
            reason="listed-only" if "listed" in lid else None) for lid in ids])
        self.assertTrue(result["status"]["running"])
        for lid in ("pendant", "canvas", "sky", "area"):
            runtime.scheduler.work(lid)
            row = self.status(runtime, lid)
            self.assertTrue(row["playback"]["running"], lid)
            self.assertIsNotNone(row["playback"]["now"]["sent"], lid)
        self.assertTrue(self.hue.frames)
        self.assertTrue(self.sky.packets)
        self.assertGreater(self.command_count("canvas"), counts["canvas"])
        self.assertGreater(self.command_count("pendant"), counts["pendant"])
        # Keep production background observations running as virtual time
        # advances; a due Canvas health read reserves its controller lane.
        for _ in range(3):
            self.clock.advance(1)
            for lid in ("pendant", "canvas", "sky", "area"):
                runtime.scheduler.work(lid)
        self.guard(runtime)
        code, result = self.request(runtime, "POST", "/api/house/stop", look="default")
        self.assertEqual(code, 200)
        self.assertFalse(result["status"]["running"])
        self.assertEqual(result["results"], [dict(light=lid, outcome="skipped" if "listed" in lid else "accepted",
            reason="listed-only" if "listed" in lid else None) for lid in ids])

        # A saved checkbox opt-out and a one-run exclude both receive zero
        # control; the two listed-only controllers remain enforced throughout.
        self.assertEqual(self.request(runtime, "POST", "/api/lights/participation", light="canvas", enabled=False,
                                      expect=1)[0], 200)
        before = {lid: self.command_count(lid) for lid in ("canvas", "sky")}
        self.refresh(runtime, "pendant", "health")
        self.refresh(runtime, "area", "health")
        self.guard(runtime)
        code, result = self.request(runtime, "POST", "/api/house/start", program="rainbow", exclude=["sky"], expect=2)
        self.assertEqual(code, 200)
        by_id = {r["light"]: (r["outcome"], r["reason"]) for r in result["results"]}
        self.assertEqual(by_id["canvas"], ("skipped", "opt-out"))
        self.assertEqual(by_id["sky"], ("skipped", "excluded"))
        self.assertEqual(by_id["panels-listed"], ("skipped", "listed-only"))
        self.assertEqual(by_id["strip-listed"], ("skipped", "listed-only"))
        for lid in ("pendant", "area", "canvas", "sky"):
            runtime.paint(lid)
        code, result = self.request(runtime, "POST", "/api/house/stop", look="default")
        self.assertEqual(code, 200)
        self.assertFalse(result["status"]["running"])
        self.assertEqual({lid: self.command_count(lid) for lid in before}, before)
        self.assertEqual(self.canvas.auth_requests, 2)
        for lid in ("panels-listed", "strip-listed"):
            self.assertFalse((self.files.state / "lights" / lid).exists())
        self.assert_public_surfaces(runtime)


class CredentialFailureTests(unittest.TestCase):
    def setUp(self):
        self.files, self.clock = Files(), Clock()
        self.addCleanup(self.files.close)

    def test_failed_save_and_failed_rollback_leave_no_restartable_candidate(self):
        original_sync, original_replace = os.fsync, os.replace
        for format in (None, "hue"):
            for existing, save_stage, stage in (
                    (False, "directory-fsync", "directory-fsync"),
                    (True, "directory-fsync", "file-fsync"),
                    (True, "directory-fsync", "replace"),
                    (True, "directory-fsync", "directory-fsync"),
                    (True, "file-fsync", "file-fsync"),
                    (True, "replace", "replace")):
                with self.subTest(format=format, existing=existing, save_stage=save_stage, stage=stage):
                    path = self.files.root / f"double-failure-{format}-{existing}-{save_stage}-{stage}"
                    previous, candidate = b"synthetic-previous-authority", b"synthetic-candidate-authority"
                    if format == "hue":
                        previous = json.dumps(dict(application_key="synthetic-previous", client_key="00" * 16)).encode()
                        candidate = json.dumps(dict(application_key="synthetic-candidate", client_key="11" * 16)).encode()
                    if existing:
                        v3._atomic(path, previous)
                    custody = v3.CredentialCustody(None, path, "device", self.clock, format=format)
                    failures = []
                    def sync(fd):
                        directory = stat.S_ISDIR(os.fstat(fd).st_mode)
                        if not failures and save_stage == ("directory-fsync" if directory else "file-fsync"):
                            failures.append("save")
                            raise OSError("synthetic save fsync failure")
                        if failures and stage == ("directory-fsync" if directory else "file-fsync"):
                            failures.append("rollback")
                            raise OSError("synthetic rollback fsync failure")
                        original_sync(fd)
                    def replace(source, target):
                        if not failures and save_stage == "replace":
                            failures.append("save")
                            raise OSError("synthetic save replace failure")
                        if failures and stage == "replace":
                            failures.append("rollback")
                            raise OSError("synthetic rollback replace failure")
                        original_replace(source, target)
                    with self.assertLogs("service.v3_runtime", level="WARNING") as logs, \
                         patch.object(v3.os, "fsync", sync), patch.object(v3.os, "replace", replace):
                        self.assertFalse(custody("device", candidate, deadline=30, is_current=lambda: True))
                    self.assertEqual(logs.output, ["WARNING:service.v3_runtime:v3-pairing-save-failed"])
                    self.assertEqual(failures[:2], ["save", "rollback"])
                    preserved = existing and (save_stage != "directory-fsync" or stage == "directory-fsync")
                    expected = custody._material(previous) if preserved else None
                    self.assertEqual(path.exists(), preserved)
                    if preserved:
                        self.assertEqual(path.read_bytes(), previous)
                        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                    self.assertEqual(custody.load(), expected)
                    restarted = v3.CredentialCustody(None, path, "device", self.clock, format=format)
                    self.assertEqual(restarted.load(), expected)
                    self.assertEqual(list(self.files.root.glob(".pending-*")), [])

    def test_preserved_previous_authority_retries_directory_fsync_best_effort(self):
        original_sync = os.fsync
        for retry_fails in (False, True):
            with self.subTest(retry_fails=retry_fails):
                path = self.files.root / f"preserved-authority-{retry_fails}"
                previous = b"synthetic-previous-authority"
                v3._atomic(path, previous)
                custody = v3.CredentialCustody(None, path, "device", self.clock)
                directory_syncs = []
                def sync(fd):
                    if stat.S_ISDIR(os.fstat(fd).st_mode):
                        directory_syncs.append(fd)
                        if len(directory_syncs) <= 2 or retry_fails:
                            raise OSError("synthetic directory fsync failure")
                    original_sync(fd)
                with self.assertLogs("service.v3_runtime", level="WARNING") as logs, \
                     patch.object(v3.os, "fsync", sync):
                    self.assertFalse(custody("device", b"synthetic-candidate-authority",
                                             deadline=30, is_current=lambda: True))
                self.assertEqual(logs.output, ["WARNING:service.v3_runtime:v3-pairing-save-failed"])
                self.assertEqual(len(directory_syncs), 3)
                self.assertEqual(path.read_bytes(), previous)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(custody.load(), previous)
                restarted = v3.CredentialCustody(None, path, "device", self.clock)
                self.assertEqual(restarted.load(), previous)
                self.assertEqual(list(self.files.root.glob(".pending-*")), [])

    def test_every_save_failure_preserves_previous_authority_or_absence(self):
        original_sync, original_replace = os.fsync, os.replace
        for existing in (False, True):
            for stage in ("file-fsync", "before-replace", "after-replace", "directory-fsync", "late", "cancel"):
                with self.subTest(existing=existing, stage=stage):
                    path = self.files.root / (str(existing) + "-" + stage)
                    previous = b"synthetic-previous-authority" if existing else None
                    if previous is not None:
                        v3._atomic(path, previous)
                    custody = v3.CredentialCustody(None, path, "canvas", self.clock)
                    deadline, current, injected = self.clock().mono + 30, [True], []
                    def sync(fd):
                        directory = stat.S_ISDIR(os.fstat(fd).st_mode)
                        if not injected and stage == ("directory-fsync" if directory else "file-fsync"):
                            injected.append(True)
                            raise OSError("synthetic fsync failure")
                        original_sync(fd)
                        if directory and not injected and stage in ("late", "cancel"):
                            injected.append(True)
                            if stage == "late":
                                self.clock.now = deadline
                            else:
                                current[0] = False
                    def replace(source, target):
                        if not injected and stage == "before-replace":
                            injected.append(True)
                            raise OSError("synthetic replace failure")
                        original_replace(source, target)
                        if not injected and stage == "after-replace":
                            injected.append(True)
                            raise OSError("synthetic post-replace failure")
                    with self.assertLogs("service.v3_runtime", level="WARNING") as logs, \
                         patch.object(v3.os, "fsync", sync), patch.object(v3.os, "replace", replace):
                        self.assertFalse(custody("canvas", b"synthetic-candidate-authority",
                                                deadline=deadline, is_current=lambda: current[0]))
                    self.assertEqual(logs.output, ["WARNING:service.v3_runtime:v3-pairing-save-failed"])
                    self.assertTrue(injected)
                    self.assertTrue(custody.load() == previous, "refused authority survived")
                    self.assertEqual(path.exists(), existing)
                    self.assertEqual(list(self.files.root.glob(".pending-*")), [])
                    if existing:
                        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_passive_loader_refuses_candidate_during_slow_directory_fsync(self):
        path = self.files.root / "authority"
        custody = v3.CredentialCustody(None, path, "canvas", self.clock)
        entered, release, result = threading.Event(), threading.Event(), []
        original_sync = os.fsync
        def sync(fd):
            original_sync(fd)
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                entered.set()
                if not release.wait(5):
                    raise AssertionError("stalled custody barrier")
        with patch.object(v3.os, "fsync", sync):
            worker = threading.Thread(target=lambda: result.append(custody("canvas", b"synthetic-only",
                deadline=30, is_current=lambda: True)))
            worker.start()
            try:
                self.assertTrue(entered.wait(5), "custody never reached fsync")
                with self.assertRaises(v3.AdapterError) as refused:
                    custody.load()
                self.assertEqual(refused.exception.word, "device-unreachable")
            finally:
                release.set()
                worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result, [True])
        self.assertTrue(custody.load() == b"synthetic-only")


if __name__ == "__main__":
    unittest.main()
