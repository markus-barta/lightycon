"""Loopback wire, isolated storage and deterministic QA controls for v3."""

from copy import deepcopy
from dataclasses import replace
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import unittest

from test_api_v3 import fake, request
from service.api_v3 import AdapterError, encode_response


class FakeControlsTests(unittest.TestCase):
    def setUp(self):
        self.runtime = fake.Runtime()
        self.addCleanup(self.runtime.close)

    def control(self, value):
        return self.runtime.handle(request("/__fake/control", value, counter=None))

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

    def test_virtual_refresh_is_independent_of_reader_polls(self):
        self.control({"action": "advance", "seconds": 301})
        api = self.runtime.api
        for light in api.status()["lights"]:
            if light["id"] == "sky":
                self.assertEqual(light["layout"]["status"], "unsupported")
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
        self.assertEqual(self.control({"action": "fault", "light": "strip", "kind": "none"})[0], 200)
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
