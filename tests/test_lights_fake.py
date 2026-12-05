"""OPS-815: dependency-free handler checks and the same outcomes over real TCP.

Only real-socket tests may skip, and only on bind EPERM/EACCES outside CI.
LIGHTS_FAKE_REQUIRE_LOOPBACK=1 makes a refused bind a failure.
"""

import ast
import errno
import http.client
import importlib.util
import io
import json
import os
import selectors
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tests/fakes/lights_fake.py"
SPEC = importlib.util.spec_from_file_location("lights_fake", SCRIPT)
lights = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(lights)


def request_bytes(method, path, headers=(), body=None):
    headers = list(headers)
    if not any(key.lower() == "host" for key, _ in headers):
        headers.append(("Host", "192.0.2.10"))
    if body is not None and not any(key.lower() == "content-length" for key, _ in headers):
        headers.append(("Content-Length", str(len(body))))
    return (f"{method} {path} HTTP/1.1\r\n" + "".join(f"{key}: {value}\r\n" for key, value in headers)
            + "\r\n").encode() + (body or b"")


class MemorySocket:
    """No sockets: exercise the shipped parser/handlers when TCP is sandboxed."""
    def __init__(self, data):
        self.source, self.output = io.BytesIO(data), io.BytesIO()

    def makefile(self, *args, **kwargs):
        return self.source

    def sendall(self, data):
        self.output.write(data)

    def settimeout(self, seconds):
        pass


def decoded(response):
    body = response.read()
    return response.status, dict(response.getheaders()), body


def wait_for_worker(case, fake, predicate, message):
    with fake.changed:
        case.assertTrue(fake.changed.wait_for(predicate, timeout=5), message)


# Literal production contract: method, target, headers, body -> status, type, Allow.
# These expectations must not be computed from the imported service handlers.
HTTP_CONTRACT = {
    "farbspiel": [
        ("GET", "/", (), None, 200, "text/html; charset=utf-8", None),
        ("GET", "/scene.js", (), None, 404, "application/json", None),
        ("GET", "/api/status", (), None, 200, "application/json", None),
        ("GET", "/api/settings", (), None, 404, "application/json", None),
        ("GET", "/api/start", (), None, 404, "application/json", None),
        ("GET", "/api/stop", (), None, 404, "application/json", None),
        ("POST", "/api/start", (), b"{}", 403, "application/json", None),
        ("POST", "/api/start", (("X-Farbspiel", "1"),), b"{}", 400, "application/json", None),
        ("POST", "/api/start", (("X-Farbspiel", "1"), ("Content-Type", "text/plain")), b"{}", 400, "application/json", None),
        ("POST", "/api/start", (("X-Farbspiel", "1"), ("Content-Type", "application/json")), b"{}", 200, "application/json", None),
        ("POST", "/api/settings", (), b"{}", 403, "application/json", None),
        ("POST", "/api/settings", (("X-Farbspiel", "1"),), b"{}", 400, "application/json", None),
        ("POST", "/api/settings", (("X-Farbspiel", "1"), ("Content-Type", "application/json")), b"{}", 200, "application/json", None),
        ("POST", "/api/stop", (), b'{"look":"off"}', 403, "application/json", None),
        ("POST", "/api/stop", (("X-Farbspiel", "1"),), b'{"look":"off"}', 400, "application/json", None),
        ("POST", "/api/stop", (("X-Farbspiel", "1"), ("Content-Type", "application/json")), b'{"look":"off"}', 200, "application/json", None),
        ("POST", "/api/status", (("X-Farbspiel", "1"), ("Content-Type", "application/json")), b"{}", 404, "application/json", None),
        ("GET", "/", (("Host", "lights.home.arpa:8766"),), None, 200, "text/html; charset=utf-8", None),
        ("GET", "/", (("Host", "example.invalid"),), None, 403, "application/json", None),
        ("OPTIONS", "/", (), None, 403, "application/json", None),
        ("HEAD", "/", (), None, 501, "application/json", None),
        ("PUT", "/", (), None, 501, "application/json", None),
    ],
}


def assert_http_contract(case, raw, service, handler=None):
    for method, path, headers, body, status, content_type, allow in HTTP_CONTRACT[service]:
        actual = raw(service, request_bytes(method, path, headers, body), handler=handler)
        case.assertEqual((actual[0], actual[1].get("Content-Type"), actual[1].get("Allow")),
                         (status, content_type, allow), f"{service} {method} {path}, headers={headers}")


def header_accesses(handler, guard):
    """Pin all header access forms, including .get(), subscripts and aliases."""
    reads = set()
    for tree in (handler, guard):
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        for node in ast.walk(tree):
            if not ((isinstance(node, ast.Attribute) and node.attr == "headers")
                    or (tree is guard and isinstance(node, ast.Name) and node.id == "headers")):
                continue
            parent = parents.get(node)
            if (isinstance(parent, ast.Call) and isinstance(parent.func, ast.Name)
                    and parent.func.id == "allowed_request"):
                continue
            if isinstance(parent, ast.Subscript) and isinstance(parent.slice, ast.Constant):
                reads.add(("subscript", parent.slice.value))
                continue
            call = parents.get(parent)
            if isinstance(parent, ast.Attribute) and isinstance(call, ast.Call) and call.args:
                key = call.args[0]
                reads.add((parent.attr, key.value if isinstance(key, ast.Constant) else "<dynamic>"))
            else:
                reads.add(("<unrecognized>", ast.dump(parent)))
    return reads


def check_cli_lifecycle(case, command, *, check_ports):
    for shutdown in ("SIGTERM", "SIGINT", "EOF"):
        with case.subTest(shutdown=shutdown):
            process = subprocess.Popen(command, env={}, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    case.assertTrue(selector.select(timeout=5), f"{shutdown}: missing startup JSON")
                line = process.stdout.readline()
                if not line:
                    case.fail(f"{shutdown}: fake exited before startup JSON: " + process.stderr.read().decode())
                ports = json.loads(line)
                case.assertEqual(set(ports), {"farbspiel", "control"})
                case.assertEqual(len(set(ports.values())), 2)
                case.assertIsNone(process.poll())
                if shutdown == "SIGTERM":
                    process.terminate()
                elif shutdown == "SIGINT":
                    process.send_signal(signal.SIGINT)
                else:
                    process.stdin.close()
                try:
                    returncode = process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    case.fail(f"{shutdown}: fake did not exit within 5 seconds")
                case.assertEqual(returncode, 0)
                case.assertEqual(process.stdout.read(), b"")
                case.assertEqual(process.stderr.read(), b"")
                if check_ports:
                    for port in ports.values():
                        with case.assertRaises(ConnectionRefusedError):
                            socket.create_connection(("127.0.0.1", port), timeout=1)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
                for stream in (process.stdin, process.stdout, process.stderr):
                    stream.close()


class Requests:
    def send(self, service, path, method="GET", headers=(), body=None):
        return self.raw(service, request_bytes(method, path, headers, body))

    def json_request(self, service, path, method="GET", value=None, headers=()):
        body = json.dumps(value).encode() if value is not None else None
        headers = list(headers)
        if body is not None:
            headers.append(("Content-Type", "application/json"))
        if service == "control":
            headers.append(("Host", f"127.0.0.1:{self.fake.ports['control']}"))
        status, _, data = self.send(service, path, method, headers, body)
        return status, json.loads(data)

    def control(self, service, **value):
        status, body = self.json_request("control", "/control", "POST", {"service": service, **value})
        self.assertEqual((status, body), (200, {"ok": True}))

    def queue(self, service, *outcomes):
        self.control(service, queue=list(outcomes))

    def farbspiel(self, path, value=None, headers=()):
        return self.json_request("farbspiel", path, "POST", value if value is not None else {},
                                 [("X-Farbspiel", "1"), *headers])


class Outcomes(Requests):
    def test_library_routes_use_real_service_and_preserve_layers_and_choices(self):
        scene = dict(name="Test scene", kind="still", colours=[dict(ct=270), dict(ct=370)],
                     tempo=None, bri=40, transition=0, plays="loop", direction="forward")
        code, result = self.farbspiel("/api/scenes/create", dict(contract_version=2, expect=0, scene=scene))
        self.assertEqual(code, 201)
        pid = result["id"]
        status = result["status"]
        self.assertEqual(status["programs"][-1]["id"], pid)
        self.assertEqual(status["programs"][-1]["group"], "mine")
        self.assertEqual(status["library_revision"], 1)
        self.assertFalse(status["running"])
        scene["name"] = "Changed scene"
        code, status = self.farbspiel("/api/scenes/update", dict(contract_version=2, expect=1, id=pid, scene=scene))
        self.assertEqual(code, 200)
        self.assertEqual(status["programs"][-1]["names"], dict(en="Changed scene", de="Changed scene"))
        for action in ("override", "hide", "reset", "restore"):
            value = dict(contract_version=2, expect=status["library_revision"], id="party")
            if action == "override": value["scene"] = scene
            code, status = self.farbspiel("/api/scenes/" + action, value)
            self.assertEqual(code, 200)
            hidden = action in ("hide", "reset")
            target = next(p for p in status["hidden_programs" if hidden else "programs"] if p["id"] == "party")
            self.assertEqual(target["edited"], action in ("override", "hide"))
        favourites = status["favourites"]
        favourites[0] = dict(id="1", name="Favourite", colour=dict(hue=270, sat=50))
        for route, value in (("favourites", dict(favourites=favourites)), ("chosen", dict(chosen="1"))):
            code, status = self.farbspiel("/api/" + route, dict(contract_version=2, expect=status["library_revision"], **value))
            self.assertEqual(code, 200)
        self.assertEqual(status["chosen"], "1")
        self.assertEqual(list(self.fake.device_calls), [])
        self.assertNotIn("Changed scene", json.dumps(list(self.fake.calls)))
        self.assertNotIn('"name": "Favourite"', json.dumps(list(self.fake.calls)))
        self.control("farbspiel", state={"settings":dict(contract_version=2, program=pid)})
        self.assertEqual(self.farbspiel("/api/settings", dict(contract_version=2, program=pid))[0], 200)
        self.assertEqual(self.farbspiel("/api/start", dict(contract_version=2))[0], 200)
        code, status = self.farbspiel("/api/scenes/delete", dict(contract_version=2, id=pid, expect=status["library_revision"]))
        self.assertEqual(code, 200)
        self.assertFalse(status["running"])
        self.assertEqual(status["last_end"]["look"], "none")
        self.assertIsNone(self.fake.controller.pending)
        self.assertEqual(self.farbspiel("/api/scenes/delete", dict(contract_version=2, id=pid))[0], 400)

    def test_library_storage_faults_refuse_without_effect_or_replay(self):
        for index, fault in enumerate(sorted(lights.LIBRARY_FAULTS), 1):
            self.queue("farbspiel", fault)
            operation = "a" * 16 + "." + str(index)
            with mock.patch("sys.stderr", new_callable=io.StringIO) as logs:
                code, error = self.farbspiel("/api/chosen", dict(contract_version=2, chosen="1", expect=0),
                                            [("X-Farbspiel-Op", operation)])
            self.assertEqual((code, error), (500, dict(error="persistence_failed")))
            self.assertIn("farbspiel: state persistence failed", logs.getvalue())
            self.assertNotIn("synthetic", logs.getvalue())
            self.assertEqual(self.farbspiel("/api/chosen", dict(contract_version=2, chosen="1"),
                             [("X-Farbspiel-Op", operation)]), (409, dict(error="stale")))
            code, status = self.json_request("farbspiel", "/api/status")
            self.assertEqual(status["chosen"], "4")
            self.assertEqual(status["library_revision"], 0)
            # Each injection tests a new failure streak. Durably repair the
            # unchanged committed image between faults, so each must log its
            # first failure even with failure-streak log suppression enabled.
            with mock.patch("sys.stderr", new_callable=io.StringIO):
                self.assertTrue(self.fake.controller.library.repair(blocking=False))
            self.assertFalse(self.fake.controller.library.repair_pending)
        self.assertEqual(self.farbspiel("/api/chosen", dict(contract_version=2, chosen="1", expect=0))[0], 200)

    def test_library_stale_and_disconnected_outcomes_still_use_library_lane(self):
        self.queue("farbspiel", "stale")
        self.assertEqual(self.farbspiel("/api/chosen", dict(contract_version=2, chosen="1"),
                         [("X-Farbspiel-Op", "a" * 16 + ".1")]), (409, dict(error="stale")))
        self.queue("farbspiel", "mqtt_disconnected")
        self.assertEqual(self.farbspiel("/api/chosen", dict(contract_version=2, chosen="1"))[0], 200)
        self.assertEqual(self.fake.controller.status()["mqtt"], "disconnected")
        self.assertEqual(self.fake.controller.status()["chosen"], "1")

    def test_v2_shape_controls_capture_and_legacy_refusals(self):
        code,status=self.json_request("farbspiel","/api/status")
        self.assertEqual(code,200)
        self.assertEqual(status["contract_version"],2)
        self.assertEqual(status["library_revision"],0)
        self.assertFalse(status["library_pending"])
        for key,value in status["lights"][0]["playback"].items():
            self.assertEqual(value,status[key])
        value=dict(contract_version=2,round=2,brightness=1,offset=359,duration=1,transition=25,plays="pingpong",direction="reverse",light="pendant")
        code,status=self.farbspiel("/api/settings",value)
        self.assertEqual(code,200)
        self.assertEqual(status["settings"]["offset"],359)
        self.assertEqual(self.farbspiel("/api/settings",{"transition":25})[0],400)
        self.assertEqual(self.farbspiel("/api/stop",{"look":"default"})[0],400)
        self.assertEqual(self.farbspiel("/api/start",{"contract_version":2,"light":"pendant"})[0],200)
        self.assertEqual(self.farbspiel("/api/stop",{"contract_version":2,"look":"default"})[0],200)
        self.assertEqual(self.fake.controller.last_end["look"],"default")
        self.control("farbspiel",state={"settings":{"contract_version":2,"offset":45,"transition":100}})
        self.assertEqual(self.fake.controller.settings["offset"],45)
        calls=self.fake.calls
        self.assertTrue(any(c.get("body")==json.dumps(value) for c in calls))

    def test_farbspiel_catalogue_and_validation_match_shipped_service(self):
        spec = importlib.util.spec_from_file_location("catalogue_reference", ROOT / "service/farbspiel.py")
        real = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(real)
        code, result = self.json_request("farbspiel", "/api/status")
        self.assertEqual(code, 200)
        self.assertEqual(result["programs"], real.catalogue(result["server_time"]))
        self.assertTrue(real.valid_programs(result["programs"]))
        self.assertEqual(len(result["programs"]), 31)
        for program in result["programs"]:
            self.assertEqual(set(program), {"id", "names", "group", "kind", "colours", "tempo", "bri", "season", "transition", "plays", "direction", "edited", "targets"})
            self.assertEqual(set(program["names"]), {"en", "de"})
            for name in program["names"].values():
                self.assertIsInstance(name, str)
                self.assertTrue(1 <= len(name) <= 32)
                self.assertFalse(any(ord(c) < 32 or ord(c) == 127 for c in name))
            self.assertEqual(self.farbspiel("/api/settings", {"program": program["id"]})[0], 200)
        names = {p["id"]: p["names"] for p in result["programs"]}
        self.assertEqual(names["cosy"], {"en": "Cosy", "de": "Gemütlich"})
        self.assertEqual(names["christmas"], {"en": "Christmas", "de": "Weihnachten"})
        for invalid in ("unknown", "", True, 1):
            self.assertEqual(self.farbspiel("/api/settings", {"program": invalid})[0], 400)
        self.assertIsNone(self.farbspiel("/api/settings", {"program": "relax", "round": 8, "offset": 180})[1]["now"]["interval"])

    def test_farbspiel_still_snapshot_uses_real_ct_and_hue_payloads(self):
        self.assertEqual(self.farbspiel("/api/settings", {
            "program": "nightlight", "duration": 0, "round": 8, "offset": 180})[0], 200)
        self.assertEqual(self.farbspiel("/api/start")[0], 200)
        wait_for_worker(self, self.fake, lambda: self.fake.controller.status()["now"]["sent"] is not None,
                        "still scene was not sent by real worker")
        code, result = self.json_request("farbspiel", "/api/status")
        self.assertEqual(code, 200)
        self.assertIsNone(result["now"]["interval"])
        self.assertEqual(result["now"]["sent"]["up"], {"ct": 500})
        self.assertEqual(result["now"]["sent"]["down"], {"hue": 30, "sat": 90})
        with self.fake.lock:
            calls = list(self.fake.device_calls)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["body"]["color_temp"], 500)
        self.assertEqual(calls[1]["body"]["color"], {"hue": 30, "saturation": 90})

    def test_pages_and_status_send_no_device_commands(self):
        self.control("farbspiel", clear_calls=True)
        for service, paths in (("farbspiel", ["/", "/api/status", "/scene.js"]),):
            for path in paths:
                status, _, _ = self.send(service, path)
                self.assertEqual(status, 404 if path == "/scene.js" else 200)
        status, calls = self.json_request("control", "/calls")
        self.assertEqual(status, 200)
        self.assertEqual(calls["device_calls"], [])
        self.assertEqual([(c["service"], c["method"], c["path"]) for c in calls["calls"]], [
            ("farbspiel", "GET", "/"), ("farbspiel", "GET", "/api/status"),
            ("farbspiel", "GET", "/scene.js")])

    def test_farbspiel_state_settings_start_stop(self):
        self.control("farbspiel", state={"settings": {"brightness": 37}, "lamps": {"up": "online"}})
        status, result = self.farbspiel("/api/start")
        self.assertEqual(status, 200)
        self.assertTrue(result["running"])
        wait_for_worker(self, self.fake, lambda: self.fake.controller.status()["now"]["sent"] is not None,
                        "real Farbspiel worker did not publish its first step")
        status, result = self.json_request("farbspiel", "/api/status")
        self.assertEqual(result["settings"]["brightness"], 37)
        self.assertEqual(result["lamps"]["up"], "online")
        self.assertEqual(result["now"]["sent"]["brightness"], 37)
        status, result = self.farbspiel("/api/stop", {"look": "off"})
        self.assertEqual(status, 200)
        self.assertFalse(result["running"])
        self.assertEqual(result["last_end"]["reason"], "user")

    def test_farbspiel_mqtt_disconnected(self):
        self.queue("farbspiel", "mqtt_disconnected")
        self.assertEqual(self.farbspiel("/api/start"), (503, {"error": "mqtt_disconnected"}))
        self.assertEqual(self.json_request("farbspiel", "/api/status")[1]["mqtt"], "disconnected")
        self.control("farbspiel", state={"mqtt": "connected"})
        self.assertEqual(self.farbspiel("/api/start")[0], 200)

    def test_farbspiel_foreign_end(self):
        self.control("farbspiel", state={"running": True})
        self.queue("farbspiel", "foreign_end")
        status, result = self.json_request("farbspiel", "/api/status")
        self.assertEqual(status, 200)
        self.assertFalse(result["running"])
        self.assertEqual(result["last_end"]["reason"], "foreign")
        self.assertEqual(result["last_end"]["look"], "none")

    def test_farbspiel_timer_end(self):
        self.control("farbspiel", state={"settings": {"duration": 0}, "running": True})
        self.queue("farbspiel", "timer_end")
        status, result = self.json_request("farbspiel", "/api/status")
        self.assertEqual(status, 200)
        self.assertFalse(result["running"])
        self.assertEqual(result["last_end"]["reason"], "timer")

    def test_real_worker_updates_control_start_restart_and_end_looks(self):
        self.control("farbspiel", state={"running": True})
        wait_for_worker(self, self.fake, lambda: self.fake.controller.status()["now"]["sent"] is not None,
                        "control start never produced now.sent without an HTTP action")
        previous = self.fake.controller.last_step
        self.control("farbspiel", state={"running": False})
        ended = self.fake.controller.status()["last_end"]
        self.assertEqual((ended["reason"], ended["look"]), ("user", self.fake.controller.settings["end"]))
        self.control("farbspiel", state={"running": True})
        wait_for_worker(self, self.fake, lambda: self.fake.controller.status()["now"]["sent"] is not None,
                        "restart within the one-second floor never produced now.sent")
        self.assertGreaterEqual(self.fake.controller.last_step, previous + 1)
        self.farbspiel("/api/stop", {"look": "off"})
        wait_for_worker(self, self.fake,
                        lambda: any(c["body"].get("state") == "OFF" for c in self.fake.device_calls),
                        "real worker did not send the pending OFF look")

    def test_real_worker_processes_foreign_correction_without_another_post(self):
        self.control("farbspiel", state={"running": True})
        wait_for_worker(self, self.fake, lambda: self.fake.controller.status()["now"]["sent"] is not None,
                        "no initial step before foreign OFF")
        self.queue("farbspiel", "foreign_end")
        self.assertFalse(self.json_request("farbspiel", "/api/status")[1]["running"])
        wait_for_worker(self, self.fake,
                        lambda: any(c["body"] == {"state": "OFF"} for c in self.fake.device_calls),
                        "real worker did not send the delayed foreign correction")

    def test_farbspiel_queued_errors_and_real_stale_operation(self):
        self.queue("farbspiel", "stale", "internal_error")
        self.assertEqual(self.json_request("farbspiel", "/api/status")[0], 200)
        self.assertEqual(self.farbspiel("/api/start")[0], 200)
        self.assertEqual([entry["outcome"] for entry in self.fake.queues["farbspiel"]], ["stale", "internal_error"])
        headers = [("X-Farbspiel-Op", "0123456789abcdef.1")]
        with mock.patch.object(self.fake.controller, "_operation", wraps=self.fake.controller._operation) as operation:
            self.assertEqual(self.farbspiel("/api/start", headers=headers), (409, {"error": "stale"}))
            operation.assert_called_with(("0123456789abcdef", 1), "play")
        self.assertEqual(self.farbspiel("/api/start"), (500, {"error": "internal"}))
        self.assertEqual(self.farbspiel("/api/start", headers=headers), (409, {"error": "stale"}))
        self.queue("farbspiel", "stale")
        self.assertEqual(self.farbspiel("/api/settings", {"brightness": 21}, headers), (409, {"error": "stale"}))
        self.assertNotEqual(self.fake.controller.settings["brightness"], 21)

    def test_farbspiel_slow_reply(self):
        self.queue("farbspiel", {"outcome": "slow_reply", "seconds": .5})
        started = time.monotonic()
        self.assertEqual(self.json_request("farbspiel", "/api/status")[0], 200)
        self.assertGreaterEqual(time.monotonic() - started, .35)


    def test_real_guards_reject_before_consuming_faults(self):
        for service, path, flag in (("farbspiel", "/api/start", "X-Farbspiel"),):
            self.queue(service, "slow_reply")
            cases = [[], [(flag, "0")], [(flag, "1"), (flag, "1")],
                     [(flag, "1"), ("Host", "example.invalid")],
                     [(flag, "1"), ("Origin", "http://example.invalid")],
                     [(flag, "1"), ("Sec-Fetch-Site", "cross-site")],
                     [(flag, "1"), ("Host", "192.0.2.10"), ("Host", "192.0.2.10")]]
            for headers in cases:
                self.assertEqual(self.send(service, path, "POST", headers, b"{}")[0], 403)
            self.assertEqual(len(self.fake.queues[service]), 1)


    def test_calls_capture_safe_headers_body_and_redact_unknown_query(self):
        self.farbspiel("/api/settings", {"brightness": 45}, [("Authorization", "synthetic-test-only"),
                                                               ("Cookie", "synthetic-test-only")])
        self.send("farbspiel", "/api/status?key=synthetic-test-only")
        self.farbspiel("/api/settings", {"key": "synthetic-test-only"})
        calls = self.json_request("control", "/calls")[1]
        self.assertNotIn("synthetic-test-only", json.dumps(calls))
        call = calls["calls"][0]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["path"], "/api/settings")
        self.assertEqual(json.loads(call["body"]), {"brightness": 45})
        self.assertIn(["x-farbspiel", "1"], call["headers"])

    def test_control_rejects_malformed_and_cross_origin_requests(self):
        invalid = [{}, {"service": "missing"}, {"service": "farbspiel", "queue": ["not_an_outcome"]},
                   {"service": "farbspiel", "state": {"lamps": {"foreign": "online"}}},
                   {"service": "farbspiel", "state": {"settings": {"brightness": 101}}},
                   {"service": "farbspiel", "queue": [{"outcome": "slow_reply", "seconds": -1}]}]
        for value in invalid:
            self.assertEqual(self.json_request("control", "/control", "POST", value)[0], 400)
        self.assertEqual(self.json_request("control", "/calls", headers=[("Origin", "http://example.invalid")])[0], 403)
        self.assertEqual(self.send("control", "/state", headers=[("Host", "example.invalid")])[0], 403)

    def test_control_rejects_unused_seconds_and_can_replace_queues(self):
        for service, outcomes in (("farbspiel", ("stale", "mqtt_disconnected", "foreign_end", "timer_end", "internal_error")),):
            for outcome in outcomes:
                value = {"service": service, "queue": [{"outcome": outcome, "seconds": .1}]}
                self.assertEqual(self.json_request("control", "/control", "POST", value)[0], 400, outcome)
        self.queue("farbspiel", "stale", "internal_error")
        self.control("farbspiel", clear_queue=True, queue=["mqtt_disconnected"])
        self.assertEqual([s["outcome"] for s in self.fake.queues["farbspiel"]], ["mqtt_disconnected"])
        self.control("farbspiel", clear_queue=True)
        self.assertFalse(self.fake.queues["farbspiel"])

    def test_failed_control_start_leaves_settings_and_queues_untouched(self):
        self.control("farbspiel", state={"mqtt": "disconnected"})
        self.queue("farbspiel", "stale")
        previous = self.fake.controller.settings.copy()
        value = {"service": "farbspiel", "state": {"settings": {"brightness": 21}, "running": True},
                 "clear_queue": True, "queue": ["internal_error"]}
        self.assertEqual(self.json_request("control", "/control", "POST", value)[0], 400)
        self.assertEqual(self.fake.controller.settings, previous)
        self.assertEqual([s["outcome"] for s in self.fake.queues["farbspiel"]], ["stale"])

    def test_literal_http_contract_for_fake_and_bare_handlers(self):
        for service, handler in (("farbspiel", self.fake.f.Handler),):
            with self.subTest(service=service, implementation="fake"):
                assert_http_contract(self, self.raw, service)
            with self.subTest(service=service, implementation="bare"):
                assert_http_contract(self, self.raw, service, handler)


class MemoryHandlerTests(Outcomes, unittest.TestCase):
    def setUp(self):
        self.fake = lights.LightsFake()
        self.addCleanup(self.fake.close)

    def raw(self, service, data, handler=None, peer="127.0.0.1"):
        self.fake.local.handler = None
        server = types.SimpleNamespace(suite=self.fake, service=service, server_port=self.fake.ports[service],
                                       controller=lights.ControllerBoundary(self.fake), page=self.fake.page,
                                       csp=self.fake.csp, scene=None, scene_etag=None)
        connection = MemorySocket(data)
        (handler or self.fake.handlers[service])(connection, (peer, 12345), server)
        response = http.client.HTTPResponse(MemorySocket(connection.output.getvalue()), method=data.split(b" ", 1)[0].decode())
        response.begin()
        return decoded(response)

    def test_pending_library_commit_keeps_candidate_private_and_allows_independent_press(self):
        entered, release = threading.Event(), threading.Event()
        original = self.fake.controller.store.write
        results = []
        def write(snapshot):
            original(snapshot)
            if snapshot["chosen"] == "1":
                entered.set()
                if not release.wait(5):
                    raise AssertionError("library barrier not released")
        with mock.patch.object(self.fake.controller.store, "write", side_effect=write):
            thread = threading.Thread(target=lambda: results.append(self.farbspiel("/api/chosen", dict(contract_version=2, chosen="1", expect=0))))
            thread.start()
            try:
                self.assertTrue(entered.wait(5))
                code, status = self.json_request("farbspiel", "/api/status")
                self.assertEqual(code, 200)
                self.assertTrue(status["library_pending"])
                self.assertEqual(status["chosen"], "4")
                self.assertEqual(status["library_revision"], 0)
                self.assertEqual(results, [])
                self.assertEqual(self.farbspiel("/api/settings", dict(brightness=17))[0], 200)
            finally:
                release.set(); thread.join(5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(results[0][0], 200)
        self.assertEqual(results[0][1]["chosen"], "1")
        self.assertEqual(results[0][1]["settings"]["brightness"], 17)
        self.assertEqual(results[0][1]["library_revision"], 1)
        self.assertFalse(results[0][1]["library_pending"])


class SafetyAndContractTests(unittest.TestCase):
    def test_file_loaded_service_resolves_its_sibling_without_checkout_on_sys_path(self):
        code = """
import importlib.util,sys
from pathlib import Path
path=Path(sys.argv[1])
spec=importlib.util.spec_from_file_location('isolated_fake',path)
fake=importlib.util.module_from_spec(spec);spec.loader.exec_module(fake)
service,=fake.load_services('2')
assert Path(service.lib.__file__)==path.parents[2]/'service/library.py'
assert service.LOOKS['default']['color_temp']==370
"""
        result = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(SCRIPT)],
                                cwd=tempfile.gettempdir(), capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")

    def test_frozen_v1_1_pin_and_v2_share_the_fail_closed_fake_boundary(self):
        for contract in ("1.1","2"):
            fake=lights.LightsFake(contract=contract)
            try:
                snapshot=fake.controller.status()
                if contract=="1.1":
                    self.assertNotIn("contract_version",snapshot)
                    self.assertEqual(set(snapshot["settings"]),{"program","round","brightness","offset","duration","end"})
                    self.assertEqual(snapshot["settings"]["end"],"warm")
                    self.assertEqual(fake.f.PROGRAM_BY_ID["rainbow"]["kind"],"ring")
                else:
                    self.assertEqual(snapshot["contract_version"],2)
                    self.assertEqual(len(snapshot["settings"]),10)
                    self.assertEqual(fake.f.PROGRAM_BY_ID["rainbow"]["kind"],"moving")
                with self.assertRaises(RuntimeError):fake.f.MQTT()
                with self.assertRaises(RuntimeError):fake.f.serve()
                self.assertEqual(len(snapshot["programs"]),31)
            finally:
                fake.close()
        with self.assertRaises(ValueError):lights.LightsFake(contract="3")

    def test_environment_guards_run_before_import_or_file_access(self):
        for name in ("MQTT_HOST", "MQTT_USER", "MQTT_PASS", "MIIO_TOKEN", "AQARA_PORT", "AQARA_PAGE_FILE",
                     "AQARA_LISTEN_ADDRESSES", "FARBSPIEL_LISTEN_ADDRESSES", "FARBSPIEL_PORT",
                     "FARBSPIEL_PAGE_FILE", "FARBSPIEL_SCENE_FILE", "STATE_DIRECTORY", "CREDENTIALS_DIRECTORY"):
            with self.subTest(name=name), mock.patch.dict(os.environ, {name: ""}), \
                    mock.patch.object(lights.tempfile, "TemporaryDirectory") as temporary:
                with self.assertRaises(ValueError):
                    lights.LightsFake()
                temporary.assert_not_called()

    def test_loopback_only_before_file_access(self):
        self.assertFalse(lights.LoopbackServer.allow_reuse_port)
        for address in ("0.0.0.0", "192.0.2.10", "198.51.100.77", "example.invalid", "::", "::1"):
            with self.subTest(address=address), mock.patch.object(lights.tempfile, "TemporaryDirectory") as temporary:
                with self.assertRaises(ValueError):
                    lights.LightsFake(bind=address)
                temporary.assert_not_called()
        # Alternate loopback aliases need not be configured on the test OS.
        server = lights.LoopbackServer.__new__(lights.LoopbackServer)
        server.server_address = ("127.0.0.2", 43210)
        with mock.patch.object(lights.socketserver.TCPServer, "server_bind"), \
                mock.patch.object(socket, "getfqdn", side_effect=AssertionError("unexpected reverse DNS")):
            server.server_bind()
        self.assertEqual((server.server_name, server.server_port), ("127.0.0.2", 43210))

    def test_import_stubs_paths_and_absence_of_real_clients(self):
        with mock.patch.object(socket.socket, "connect", side_effect=AssertionError("outbound connect")), \
                mock.patch.object(socket.socket, "sendto", side_effect=AssertionError("outbound UDP")):
            fake = lights.LightsFake()
            try:
                root = Path(fake.temporary.name).resolve()
                self.assertTrue(fake.controller.state_dir.resolve().is_relative_to(root))
                self.assertEqual(Path(fake.f.__file__), ROOT / "service/farbspiel.py")
                self.assertEqual(set(fake.handlers), {"farbspiel", "control"})
                for entry in (fake.f.MQTT, fake.f.serve):
                    with self.assertRaises(RuntimeError):
                        entry()
            finally:
                fake.close()
            self.assertFalse(root.exists())

    def test_pinned_route_method_header_contract_and_inherited_dispatch(self):
        fake = lights.LightsFake()
        self.addCleanup(fake.close)
        expected = {
            "farbspiel": ({"/", "/scene.js", "/api/status", "/api/settings", "/api/start", "/api/stop"},
                          {"Host", "Origin", "Sec-Fetch-Site", "If-None-Match", "X-Farbspiel", "X-Farbspiel-Op",
                           "Content-Length", "Content-Type", "Transfer-Encoding"}),
        }
        for service, module, real in (("farbspiel", fake.f, fake.f.Handler),):
            tree = ast.parse(Path(module.__file__).read_text())
            handler = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == real.__name__)
            guard = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "allowed_request")
            routes = {node.value for node in ast.walk(handler) if isinstance(node, ast.Constant)
                      and isinstance(node.value, str) and node.value.startswith("/")}
            self.assertEqual(routes, expected[service][0])
            self.assertEqual(header_accesses(handler, guard), {("get_all", key) for key in expected[service][1]})
            methods = {name[3:] for name in vars(real) if name.startswith("do_")}
            self.assertEqual(methods, {"GET", "POST", "OPTIONS"})
            for method in methods:
                self.assertIs(getattr(fake.handlers[service], "do_" + method), getattr(real, "do_" + method))
            dispatch = "handle_api" if service == "farbspiel" else "_handle"
            self.assertIs(getattr(fake.handlers[service], dispatch), getattr(real, dispatch))
        self.assertEqual(fake.f.ALLOWED_HOSTS, frozenset((
            "127.0.0.1", "127.0.0.1:8766", "192.0.2.10", "192.0.2.10:8766",
            "localhost", "localhost:8766",
            "lights-host", "lights-host:8766", "lights.home.arpa", "lights.home.arpa:8766")))

    def test_disallowed_peer_is_rejected_by_real_and_fake_handlers_in_memory(self):
        probe = MemoryHandlerTests()
        probe.setUp()
        self.addCleanup(probe.doCleanups)
        for service, real in (("farbspiel", probe.fake.f.Handler),):
            module = probe.fake.f
            self.assertTrue(module.allowed_peer("127.0.0.1"))
            self.assertTrue(module.allowed_peer("::1"))
            for peer in ("203.0.113.8", "203.0.113.9", "invalid"):
                self.assertFalse(module.allowed_peer(peer), (service, peer))
                for handler in (None, real):
                    self.assertEqual(probe.raw(service, request_bytes("GET", "/"), handler, peer)[0], 403)

    def test_process_audit_blocks_outbound_before_any_network_operation(self):
        lights.guard_network()
        for event, args in (
                ("socket.connect", (None, ("192.0.2.10", 8766))),
                ("socket.sendto", (None, b"test", ("192.0.2.16", 54321))),
                ("socket.sendmsg", (None, ("203.0.113.8", 9))),
                ("socket.bind", (None, ("0.0.0.0", 0))),
                ("socket.getaddrinfo", ("example.invalid", 80, 0, 0, 0)),
                ("socket.gethostbyname", ("example.invalid",)),
                ("socket.gethostbyaddr", ("192.0.2.10",)),
                ("socket.getnameinfo", (("192.0.2.10", 80), 0)),
                ("socket.gethostbyaddr", ("127.0.0.2",)),
                ("socket.getnameinfo", (("127.0.0.2", 80), 0))):
            with self.subTest(event=event), self.assertRaises(PermissionError):
                sys.audit(event, *args)
        # Audit-event probes above never open a socket or perform a name lookup.
        for event, args in (("socket.connect", (None, ("127.0.0.2", 9))),
                            ("socket.getaddrinfo", ("127.0.0.1", 80, 0, 0, 0))):
            sys.audit(event, *args)

    def test_literal_contract_rejects_temporary_service_mutants(self):
        mutations = (
            ("farbspiel", "route", 'elif self.path == "/api/status":', 'elif self.path == "/api/changed":'),
            ("farbspiel", "GET start", 'if self.path == "/":', 'if self.path == "/api/start":'),
            ("farbspiel", "required header", 'get_all("X-Farbspiel", [])', 'get_all("X-Changed", [])'),
            ("farbspiel", "content type", 'else "application/json")', 'else "text/plain")'),
            ("farbspiel", "host list", 'hosts[0].lower() in ALLOWED_HOSTS', 'hosts[0].lower() == "changed.invalid"'),
        )
        original_loader = lights.load_services
        service_files = {"farbspiel": "farbspiel.py"}
        for service, label, old, new in mutations:
            with self.subTest(service=service, mutation=label), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                source_root = root / "service"
                source_root.mkdir(parents=True)
                (source_root / "library.py").write_bytes((ROOT / "service/library.py").read_bytes())
                for filename in service_files.values():
                    source = (ROOT / "service" / filename).read_text()
                    if filename == service_files[service]:
                        self.assertIn(old, source, "mutation target changed; update the proof")
                        source = source.replace(old, new)
                    (source_root / filename).write_text(source)

                def load_mutant(contract="2"):
                    with mock.patch.object(lights, "ROOT", root):
                        return original_loader()

                probe = MemoryHandlerTests()
                with mock.patch.object(lights, "load_services", side_effect=load_mutant):
                    probe.setUp()
                try:
                    with self.assertRaises(AssertionError, msg=f"literal table accepted {service} {label} mutant"):
                        assert_http_contract(self, probe.raw, service)
                finally:
                    probe.doCleanups()

    def test_header_pin_catches_get_subscript_and_alias_reads(self):
        for expression, expected in (('self.headers.get("X-New")', ("get", "X-New")),
                                     ('self.headers["X-New"]', ("subscript", "X-New")),
                                     ('alias = self.headers', None)):
            tree = ast.parse("class H:\n def route(self):\n  " + expression)
            reads = header_accesses(tree, ast.parse("def allowed_request(headers): pass"))
            self.assertTrue(reads)
            if expected:
                self.assertIn(expected, reads)
            else:
                self.assertTrue(any(kind == "<unrecognized>" for kind, _ in reads))

    def test_cli_rejects_environment_and_non_loopback_without_binding(self):
        for args, environment in ((["--bind", "192.0.2.10"], {}), ([], {"MQTT_PASS": ""})):
            result = subprocess.run([sys.executable, "-B", str(SCRIPT), *args], env=environment,
                                    capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, b"")

    def test_imports_and_loads_without_site_packages(self):
        source = ("import importlib.util,sys; s=importlib.util.spec_from_file_location('lights',sys.argv[1]); "
                  "m=importlib.util.module_from_spec(s); s.loader.exec_module(m); f=m.LightsFake(); f.close()")
        result = subprocess.run([sys.executable, "-S", "-B", "-c", source, str(SCRIPT)], env={},
                                capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(result.stdout, b"")

    def test_cli_watcher_handles_sigterm_and_eof_without_socket_permissions(self):
        source = """
import importlib.util, queue, sys, threading
spec = importlib.util.spec_from_file_location('lights', sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
class NoListeners:
    def __init__(self, **kwargs):
        self.stop = threading.Event()
        self.exits = queue.SimpleQueue()
        self.failure = None
    def start(self):
        return {'farbspiel': 1, 'control': 2}
    def close(self):
        self.stop.set()
module.LightsFake = NoListeners
raise SystemExit(module.main([]))
"""
        check_cli_lifecycle(self, [sys.executable, "-S", "-B", "-c", source, str(SCRIPT)], check_ports=False)
        closed_stdin = source.replace("raise SystemExit(module.main([]))",
                                      "sys.stdin = None\nraise SystemExit(module.main([]))")
        result = subprocess.run([sys.executable, "-S", "-B", "-c", closed_stdin, str(SCRIPT)],
                                env={}, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(set(json.loads(result.stdout)), {"farbspiel", "control"})
        self.assertEqual(result.stderr, b"")

    def test_cli_handles_signal_delivered_to_worker_thread(self):
        source = """
import importlib.util, queue, signal, sys, threading
spec = importlib.util.spec_from_file_location('lights', sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
entered = threading.Event()
class WorkerSignalQueue(queue.SimpleQueue):
    def get(self, *args, **kwargs):
        entered.set()
        return super().get(*args, **kwargs)
def relay():
    entered.wait()
    signal.pthread_kill(threading.get_ident(), int(sys.argv[2]))
class NoListeners:
    def __init__(self, **kwargs):
        self.stop = threading.Event()
        self.exits = WorkerSignalQueue()
        self.failure = None
    def start(self):
        threading.Thread(target=relay, daemon=True).start()
        return {'farbspiel': 1, 'control': 2}
    def close(self):
        self.stop.set()
module.LightsFake = NoListeners
# Keep Python bytecode together between entered.set() and the native get().
# The relay can run once get() releases the GIL to wait for an empty queue.
sys.setswitchinterval(60)
raise SystemExit(module.main([]))
"""
        for shutdown in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(shutdown=shutdown.name):
                process = subprocess.Popen([sys.executable, "-S", "-B", "-c", source, str(SCRIPT), str(shutdown.value)],
                                           env={}, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                try:
                    self.assertEqual(process.wait(timeout=5), 0)
                    self.assertEqual(set(json.loads(process.stdout.read())), {"farbspiel", "control"})
                    self.assertEqual(process.stderr.read(), b"")
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=5)
                    for stream in (process.stdin, process.stdout, process.stderr):
                        stream.close()

    def test_loopback_gate_never_skips_required_or_unexpected_failures(self):
        for error, environment, expected in (
                (PermissionError(errno.EPERM, "sandbox"), {}, unittest.SkipTest),
                (PermissionError(errno.EACCES, "sandbox"), {}, unittest.SkipTest),
                (PermissionError(errno.EPERM, "sandbox"), {"CI": "true"}, PermissionError),
                (PermissionError(errno.EPERM, "sandbox"), {"LIGHTS_FAKE_REQUIRE_LOOPBACK": "1"}, PermissionError),
                (OSError(errno.EADDRINUSE, "unexpected"), {}, OSError)):
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(socket, "socket") as factory:
                factory.return_value.__enter__.return_value.bind.side_effect = error
                with self.assertRaises(expected):
                    RealSocketTests.setUpClass()

    def test_listener_refusal_recovery_and_cleanup_without_socket_permissions(self):
        # Exercise the actual lifecycle/threads with a transport that never binds.
        class Listener:
            def __init__(self, address, handler):
                self.server_port = address[1] or 45000 + len(created)
                self.stopped = threading.Event()
                self.closed = False
                created.append(self)

            def serve_forever(self, **kwargs):
                self.stopped.wait()

            def shutdown(self):
                self.stopped.set()

            def close_connections(self):
                pass

            def server_close(self):
                self.closed = True

        created = []
        with mock.patch.object(lights, "LoopbackServer", Listener):
            fake = lights.LightsFake()
            try:
                original_hosts = {service: set(module.ALLOWED_HOSTS) for service, module in
                                  (("farbspiel", fake.f),)}
                ports = fake.start()
                for service, module in (("farbspiel", fake.f),):
                    expected = original_hosts[service] | {
                        host + ":" + str(ports[service]) for host in original_hosts[service] if ":" not in host}
                    self.assertEqual(module.ALLOWED_HOSTS, expected)
                old = fake.servers["farbspiel"]
                fake.control({"service": "farbspiel", "queue": [{"outcome": "connection_refused", "seconds": .02}]})
                self.assertTrue(old.closed)
                self.assertNotIn("farbspiel", fake.servers)
                fake.refusals["farbspiel"].join(timeout=2)
                self.assertIsNot(old, fake.servers["farbspiel"])
                self.assertEqual(fake.ports, ports)
                fake.control({"service": "farbspiel", "queue": [{"outcome": "connection_refused", "seconds": 30}]})
                fake.close()
                self.assertTrue(all(server.closed for server in created))
                self.assertTrue(all(not thread.is_alive() for thread in fake.threads + list(fake.refusals.values())))
            finally:
                fake.close()
            fake = lights.LightsFake()
            try:
                fake.start()
                with mock.patch.object(fake, "_listen", side_effect=OSError("port occupied")):
                    fake.control({"service": "farbspiel", "queue": [
                        {"outcome": "connection_refused", "seconds": .02}]})
                    fake.refusals["farbspiel"].join(timeout=2)
                self.assertFalse(fake.refusals["farbspiel"].is_alive(), "failed rebind left a live refusal thread")
                self.assertTrue(fake.stop.is_set())
                self.assertIn("could not reopen farbspiel listener", fake.failure)
                self.assertEqual(fake.exits.get_nowait(), "failure")
            finally:
                fake.close()


class RealSocketTests(Outcomes, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
        except OSError as error:
            if (error.errno in {errno.EPERM, errno.EACCES} and os.environ.get("CI") != "true"
                    and os.environ.get("LIGHTS_FAKE_REQUIRE_LOOPBACK") != "1"):
                raise unittest.SkipTest("sandbox denies loopback bind (EPERM/EACCES); real TCP checks not run")
            raise

    def setUp(self):
        self.fake = lights.LightsFake()
        self.addCleanup(lambda: self.fake.close())
        self.fake.start()

    def raw(self, service, data, handler=None):
        if handler is not None:
            server = self.fake.servers[service]
            original = server.RequestHandlerClass
            server.RequestHandlerClass = handler
        try:
            with socket.create_connection(("127.0.0.1", self.fake.ports[service]), timeout=3) as connection:
                connection.sendall(data)
                response = http.client.HTTPResponse(connection, method=data.split(b" ", 1)[0].decode())
                response.begin()
                return decoded(response)
        except (OSError, http.client.HTTPException) as error:
            if hasattr(error, "add_note"):
                target = lights.safe_path(data.split(b" ", 2)[1].decode())
                error.add_note(f"{service} TCP {self.fake.bind}:{self.fake.ports[service]} {target}")
            raise
        finally:
            if handler is not None:
                server.RequestHandlerClass = original

    def test_explicit_port_and_host_mapping_preserves_origin_guards(self):
        for service in lights.SERVICES:
            port = self.fake.ports[service]
            host = f"192.0.2.10:{port}"
            for authority in ("192.0.2.10", host, f"127.0.0.1:{port}"):
                self.assertEqual(self.send(service, "/", headers=[("Host", authority), ("Origin", "http://" + authority)])[0], 200)
            self.assertEqual(self.send(service, "/", headers=[("Host", host), ("Origin", "http://192.0.2.10")])[0], 403)
            self.assertEqual(self.send(service, "/", headers=[("Host", "192.0.2.10:1")])[0], 403)
        ports = self.fake.ports.copy()
        self.fake.close()
        self.fake = lights.LightsFake(**{service + "_port": port for service, port in ports.items()})
        self.assertEqual(self.fake.start(), ports)

    def test_connection_refused_for_a_time_and_same_port_recovery(self):
        for service in lights.SERVICES:
            port = self.fake.ports[service]
            self.queue(service, {"outcome": "connection_refused", "seconds": 1})
            with self.assertRaises(ConnectionRefusedError):
                self.send(service, "/")
            self.assertEqual(self.json_request("control", "/state")[0], 200)
            self.fake.refusals[service].join(timeout=5)
            self.assertFalse(self.fake.refusals[service].is_alive(), f"{service} refusal did not finish")
            self.assertIsNone(self.fake.failure, f"{service} failed to rebind: {self.fake.failure}")
            self.assertIn(service, self.fake.servers, f"{service} listener missing after refusal")
            self.assertEqual(self.send(service, "/")[0], 200)
            self.assertEqual(self.fake.ports[service], port)

    def test_idle_connections_close_on_refusal_and_shutdown(self):
        for service in lights.SERVICES:
            server = self.fake.servers[service]
            with socket.create_connection((self.fake.bind, self.fake.ports[service]), timeout=3) as idle:
                with server.connection_changed:
                    self.assertTrue(server.connection_changed.wait_for(lambda: bool(server.connections), timeout=3),
                                    f"{service} did not accept the idle connection")
                self.queue(service, {"outcome": "connection_refused", "seconds": 1})
                self.assertEqual(idle.recv(1), b"", f"{service} left an idle connection open during refusal")
                self.fake.refusals[service].join(timeout=5)
                self.assertIsNone(self.fake.failure, f"{service} could not resume: {self.fake.failure}")
        server = self.fake.servers["farbspiel"]
        with socket.create_connection((self.fake.bind, self.fake.ports["farbspiel"]), timeout=3) as idle:
            idle.sendall(request_bytes("POST", "/api/settings", [("X-Farbspiel", "1"),
                          ("Content-Type", "application/json"),
                          ("Content-Length", "100")], b"{"))
            with server.connection_changed:
                self.assertTrue(server.connection_changed.wait_for(lambda: bool(server.connections), timeout=3),
                                "listener did not accept incomplete body")
            self.fake.close()
            # Closing the connection may let the real handler send its final error.
            try:
                while idle.recv(4096):
                    pass
            except ConnectionResetError:
                pass
        self.assertTrue(all(not thread.is_alive() for thread in self.fake.threads))

    def test_listener_binding_never_resolves_a_hostname(self):
        self.fake.close()
        with mock.patch.object(socket, "getfqdn", side_effect=AssertionError("unexpected DNS lookup")):
            self.fake = lights.LightsFake()
            ports = self.fake.start()
        with socket.create_connection((self.fake.bind, ports["farbspiel"]), timeout=3) as connection:
            connection.sendall(request_bytes("GET", "/"))
            response = http.client.HTTPResponse(connection)
            response.begin()
            self.assertEqual(response.status, 200)
            response.read()

    def test_cli_exits_nonzero_with_diagnostic_if_refusal_port_is_taken(self):
        process = subprocess.Popen([sys.executable, "-B", str(SCRIPT)], env={}, stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                self.assertTrue(selector.select(timeout=5), "child fake missing startup JSON")
            line = process.stdout.readline()
            self.assertTrue(line, "child fake exited before startup JSON")
            ports = json.loads(line)
            connection = http.client.HTTPConnection("127.0.0.1", ports["control"], timeout=3)
            try:
                connection.request("POST", "/control", json.dumps({"service": "farbspiel", "queue": [
                    {"outcome": "connection_refused", "seconds": 1}]}), {"Content-Type": "application/json"})
                response = connection.getresponse()
                self.assertEqual(response.status, 200, response.read())
            finally:
                connection.close()
            with socket.socket() as occupied:
                occupied.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                occupied.bind(("127.0.0.1", ports["farbspiel"]))
                occupied.listen()
                self.assertEqual(process.wait(timeout=5), 2, "stolen refusal port must fail the process")
            self.assertIn(b"could not reopen farbspiel listener", process.stderr.read())
            self.assertEqual(process.stdout.read(), b"")
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=5)
            for stream in (process.stdin, process.stdout, process.stderr):
                stream.close()


    def test_cli_start_line_sigterm_and_stdin_eof(self):
        check_cli_lifecycle(self, [sys.executable, "-B", str(SCRIPT)], check_ports=True)


if __name__ == "__main__":
    unittest.main()
