"""OPS-815: dependency-free handler checks and the same outcomes over real TCP.

Only real-socket tests may skip, and only on bind EPERM/EACCES outside CI.
HSB1_LIGHTS_REQUIRE_LOOPBACK=1 makes a refused bind a failure.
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
SPEC = importlib.util.spec_from_file_location("hsb1_lights_fake", SCRIPT)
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
    "nachtlicht": [
        ("GET", "/", (), None, 200, "text/html; charset=utf-8", None),
        ("POST", "/", (), None, 405, "text/plain; charset=utf-8", "GET"),
        ("GET", "/get?hub=plug", (), None, 200, "application/json; charset=utf-8", None),
        ("POST", "/get?hub=plug", (), None, 405, "text/plain; charset=utf-8", "GET"),
        ("GET", "/presets", (), None, 200, "application/json; charset=utf-8", None),
        ("POST", "/presets", (), None, 405, "text/plain; charset=utf-8", "GET"),
        ("GET", "/config", (), None, 200, "application/json; charset=utf-8", None),
        ("POST", "/config", (), None, 405, "text/plain; charset=utf-8", "GET"),
        ("GET", "/signal?hub=round", (), None, 200, "application/json; charset=utf-8", None),
        ("POST", "/signal?hub=round", (), None, 405, "text/plain; charset=utf-8", "GET"),
        ("GET", "/set?hub=plug&rgb=123456&bri=1", (), None, 403, "text/html;charset=utf-8", None),
        ("GET", "/set?hub=plug&rgb=123456&bri=1", (("X-Nightlight", "1"),), None, 200, "application/json; charset=utf-8", None),
        ("POST", "/set?hub=plug&rgb=123456&bri=1", (("X-Nightlight", "1"),), None, 200, "application/json; charset=utf-8", None),
        ("GET", "/tone?hub=plug&id=0&vol=0", (), None, 403, "text/html;charset=utf-8", None),
        ("GET", "/tone?hub=plug&id=0&vol=0", (("X-Nightlight", "1"),), None, 200, "application/json; charset=utf-8", None),
        ("POST", "/tone?hub=plug&id=0&vol=0", (("X-Nightlight", "1"),), None, 200, "application/json; charset=utf-8", None),
        ("GET", "/stop?hub=plug", (), None, 403, "text/html;charset=utf-8", None),
        ("GET", "/stop?hub=plug", (("X-Nightlight", "1"),), None, 200, "application/json; charset=utf-8", None),
        ("POST", "/stop?hub=plug", (("X-Nightlight", "1"),), None, 200, "application/json; charset=utf-8", None),
        ("GET", "/preset?hub=plug&id=nacht&name=Test", (), None, 403, "text/html;charset=utf-8", None),
        ("GET", "/preset?hub=plug&id=nacht&name=Test", (("X-Nightlight", "1"),), None, 200, "application/json; charset=utf-8", None),
        ("POST", "/preset?hub=plug&id=nacht&name=Test", (("X-Nightlight", "1"),), None, 200, "application/json; charset=utf-8", None),
        ("GET", "/apply?hub=plug&preset=nacht", (), None, 403, "text/html;charset=utf-8", None),
        ("GET", "/apply?hub=plug&preset=nacht", (("X-Nightlight", "1"),), None, 200, "application/json; charset=utf-8", None),
        ("POST", "/apply?hub=plug&preset=nacht", (("X-Nightlight", "1"),), None, 200, "application/json; charset=utf-8", None),
        ("GET", "/settings?hub=plug", (), None, 403, "text/html;charset=utf-8", None),
        ("GET", "/settings?hub=plug", (("X-Nightlight", "1"),), None, 200, "application/json; charset=utf-8", None),
        ("POST", "/settings?hub=plug", (("X-Nightlight", "1"),), None, 200, "application/json; charset=utf-8", None),
        ("GET", "/seen?hub=plug", (), None, 403, "text/html;charset=utf-8", None),
        ("GET", "/seen?hub=plug", (("X-Nightlight", "1"),), None, 200, "application/json; charset=utf-8", None),
        ("POST", "/seen?hub=plug", (("X-Nightlight", "1"),), None, 200, "application/json; charset=utf-8", None),
        ("GET", "/signal-test?hub=plug&rule=idle", (), None, 403, "text/html;charset=utf-8", None),
        ("GET", "/signal-test?hub=plug&rule=idle", (("X-Nightlight", "1"),), None, 200, "application/json; charset=utf-8", None),
        ("POST", "/signal-test?hub=plug&rule=idle", (("X-Nightlight", "1"),), None, 200, "application/json; charset=utf-8", None),
        ("GET", "/desk", (("X-Nightlight", "1"), ("X-Nightlight-Mode", "erwachsen")), None, 403, "text/html;charset=utf-8", None),
        ("POST", "/desk", (("X-Nightlight", "1"),), b"{}", 403, "text/html;charset=utf-8", None),
        ("POST", "/desk", (("X-Nightlight", "1"), ("X-Nightlight-Mode", "erwachsen")), b"{}", 400, "application/json; charset=utf-8", None),
        ("POST", "/desk", (("X-Nightlight", "1"), ("X-Nightlight-Mode", "erwachsen"), ("Content-Type", "application/json")), b'{"hub":"plug"}', 400, "application/json; charset=utf-8", None),
        ("GET", "/desk-test", (("X-Nightlight", "1"),), None, 403, "text/html;charset=utf-8", None),
        ("POST", "/desk-test", (("X-Nightlight", "1"),), b"{}", 403, "text/html;charset=utf-8", None),
        ("POST", "/desk-test", (("X-Nightlight", "1"), ("X-Nightlight-Mode", "erwachsen"), ("Content-Type", "application/json")), b'{"hub":"plug"}', 400, "application/json; charset=utf-8", None),
        ("GET", "/", (("Host", "lights.home.arpa:8765"),), None, 200, "text/html; charset=utf-8", None),
        ("OPTIONS", "/", (), None, 403, "text/html;charset=utf-8", None),
        ("HEAD", "/", (), None, 501, "text/html;charset=utf-8", None),
        ("PUT", "/", (), None, 501, "text/html;charset=utf-8", None),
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
                case.assertEqual(set(ports), {"farbspiel", "nachtlicht", "control"})
                case.assertEqual(len(set(ports.values())), 3)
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
    def test_farbspiel_catalogue_and_validation_match_shipped_service(self):
        spec = importlib.util.spec_from_file_location("catalogue_reference", ROOT / "hosts/lights-host/farbspiel.py")
        real = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(real)
        code, result = self.json_request("farbspiel", "/api/status")
        self.assertEqual(code, 200)
        self.assertEqual(result["programs"], real.catalogue(result["server_time"]))
        self.assertTrue(real.valid_programs(result["programs"]))
        self.assertEqual(len(result["programs"]), 31)
        for program in result["programs"]:
            self.assertEqual(set(program), {"id", "names", "group", "kind", "colours", "tempo", "bri", "season"})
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
        for service, paths in (("farbspiel", ["/", "/api/status", "/scene.js"]),
                               ("nachtlicht", ["/", "/presets", "/config", "/signal?hub=round"])):
            for path in paths:
                status, _, _ = self.send(service, path)
                self.assertEqual(status, 404 if path == "/scene.js" else 200)
        status, calls = self.json_request("control", "/calls")
        self.assertEqual(status, 200)
        self.assertEqual(calls["device_calls"], [])
        self.assertEqual([(c["service"], c["method"], c["path"]) for c in calls["calls"]], [
            ("farbspiel", "GET", "/"), ("farbspiel", "GET", "/api/status"),
            ("farbspiel", "GET", "/scene.js"), ("nachtlicht", "GET", "/"),
            ("nachtlicht", "GET", "/presets"), ("nachtlicht", "GET", "/config"),
            ("nachtlicht", "GET", "/signal?hub=round")])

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

    def test_nachtlicht_light_state_and_real_set(self):
        self.control("nachtlicht", state={"lights": {"plug": {"rgb": "123456", "bri": 23, "illumination": 7}}})
        status, result = self.json_request("nachtlicht", "/get?hub=plug")
        self.assertEqual(status, 200)
        self.assertEqual((result["rgb"], result["brightness"], result["illumination"]), ("123456", 23, 7))
        status, result = self.json_request("nachtlicht", "/set?hub=round&rgb=ABCDEF&bri=80", "POST",
                                          headers=[("X-Nightlight", "1")])
        self.assertTrue(result["ok"])
        self.assertEqual(result["brightness"], 50)
        self.assertTrue(result["capped"])
        self.assertEqual(self.json_request("nachtlicht", "/get?hub=round")[1]["rgb"], "ABCDEF")

    def test_nachtlicht_presets_use_real_storage_and_apply(self):
        place = {"id": "nacht", "name": "Test", "rgb": "123456", "bri": 17}
        self.control("nachtlicht", state={"presets": {"plug": [place]}})
        self.assertEqual(self.json_request("nachtlicht", "/presets")[1]["presets"]["plug"], [place])
        result = self.json_request("nachtlicht", "/apply?hub=plug&preset=nacht", "POST",
                                   headers=[("X-Nightlight", "1")])[1]
        self.assertTrue(result["ok"])
        self.assertEqual((result["rgb"], result["brightness"]), ("123456", 17))
        self.assertTrue(self.fake.n.PRESET_FILE.is_file())

    def test_nachtlicht_hub_busy_device_error_timeout(self):
        self.queue("nachtlicht", "hub_busy", "device_error", "timeout")
        responses = [self.json_request("nachtlicht", "/get?hub=plug") for _ in range(3)]
        self.assertTrue(all(status == 200 and result["ok"] is False for status, result in responses))
        self.assertEqual(responses[0][1]["code"], "hub_busy")
        self.assertEqual(responses[1][1]["error"], self.fake.n.error_response(self.fake.n.DeviceError())["error"])
        self.assertEqual(responses[2][1]["code"], "hub_unavailable")
        self.assertEqual(responses[2][1]["attempts"], self.fake.n.ATTEMPTS)
        self.assertTrue(self.json_request("nachtlicht", "/get?hub=plug")[1]["ok"])

    def test_nachtlicht_slow_reply(self):
        self.queue("nachtlicht", {"outcome": "slow_reply", "seconds": .5})
        started = time.monotonic()
        self.assertTrue(self.json_request("nachtlicht", "/get?hub=plug")[1]["ok"])
        self.assertGreaterEqual(time.monotonic() - started, .35)

    def test_nachtlicht_slow_ndjson_and_stream_cut(self):
        for outcome in ("slow_ndjson", "stream_cut"):
            self.queue("nachtlicht", {"outcome": outcome, "seconds": .02})
            started = time.monotonic()
            status, headers, body = self.send("nachtlicht", "/get?hub=plug",
                                               headers=[("Accept", "application/x-ndjson")])
            self.assertEqual(status, 200)
            self.assertTrue(headers["Content-Type"].startswith("application/x-ndjson"))
            self.assertGreaterEqual(time.monotonic() - started, .075)
            lines = body.splitlines()
            self.assertEqual([json.loads(line)["progress"] for line in lines[:-1]], [1, 2, 3, 4])
            if outcome == "slow_ndjson":
                self.assertTrue(body.endswith(b"\n"))
                self.assertTrue(json.loads(lines[-1])["ok"])
            else:
                self.assertFalse(body.endswith(b"\n"))
                with self.assertRaises(json.JSONDecodeError):
                    json.loads(lines[-1])

    def test_nachtlicht_timeout_ndjson_keeps_progress_and_final_verdict(self):
        self.queue("nachtlicht", {"outcome": "timeout", "seconds": .15})
        started = time.monotonic()
        status, _, body = self.send("nachtlicht", "/get?hub=plug", headers=[("Accept", "application/x-ndjson")])
        self.assertEqual(status, 200)
        lines = [json.loads(line) for line in body.splitlines()]
        self.assertEqual([line["progress"] for line in lines[:-1]], [1, 2, 3, 4])
        self.assertEqual(lines[-1]["code"], "hub_unavailable")
        self.assertGreaterEqual(time.monotonic() - started, .5)

    def test_busy_waits_and_covers_all_valid_hub_scopes(self):
        paths = ("/get", "/preset?id=nacht&name=Test", "/settings", "/signal", "/seen")
        for path in paths:
            self.queue("nachtlicht", {"outcome": "hub_busy", "seconds": .1})
            target = path + ("&" if "?" in path else "?") + "hub=plug"
            started = time.monotonic()
            status, result = self.json_request("nachtlicht", target, headers=[("X-Nightlight", "1")])
            self.assertEqual((status, result["code"]), (200, "hub_busy"), target)
            self.assertGreaterEqual(time.monotonic() - started, .08, target)
        self.queue("nachtlicht", "hub_busy")
        invalid = self.json_request("nachtlicht", "/get?hub=missing")[1]
        self.assertNotEqual(invalid.get("code"), "hub_busy")
        self.assertEqual(len(self.fake.queues["nachtlicht"]), 1)

    def test_stream_cut_waits_for_ndjson_and_can_cut_after_progress_n(self):
        for count in (1, 2, 3, 4):
            self.queue("nachtlicht", {"outcome": "stream_cut", "seconds": .02, "after_progress": count})
            self.assertTrue(self.json_request("nachtlicht", "/get?hub=plug")[1]["ok"])
            self.assertEqual(len(self.fake.queues["nachtlicht"]), 1)
            status, _, body = self.send("nachtlicht", "/get?hub=plug", headers=[("Accept", "application/x-ndjson")])
            self.assertEqual(status, 200)
            lines = body.splitlines()
            self.assertEqual([json.loads(line)["progress"] for line in lines[:-1]], list(range(1, count + 1)))
            self.assertEqual(lines[-1], b'{"progress":')
            self.assertFalse(self.fake.queues["nachtlicht"])

    def test_set_echo_uses_only_one_delayed_attempt(self):
        self.queue("nachtlicht", {"outcome": "slow_ndjson", "seconds": .1})
        with mock.patch.object(self.fake.stop, "wait", wraps=self.fake.stop.wait) as delay:
            status, _, body = self.send("nachtlicht", "/set?hub=plug&rgb=123456&bri=1", "POST",
                                       [("X-Nightlight", "1"), ("Accept", "application/x-ndjson")])
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(body.splitlines()[-1])["ok"])
            self.assertEqual(delay.call_args_list, [mock.call(.1)] * 5,
                             "four command attempts plus one echo, with no second retry loop")

    def test_real_guards_reject_before_consuming_faults(self):
        for service, path, flag in (("farbspiel", "/api/start", "X-Farbspiel"),
                                     ("nachtlicht", "/set?hub=plug&rgb=123456&bri=5", "X-Nightlight")):
            self.queue(service, "slow_reply")
            cases = [[], [(flag, "0")], [(flag, "1"), (flag, "1")],
                     [(flag, "1"), ("Host", "example.invalid")],
                     [(flag, "1"), ("Origin", "http://example.invalid")],
                     [(flag, "1"), ("Sec-Fetch-Site", "cross-site")],
                     [(flag, "1"), ("Host", "192.0.2.10"), ("Host", "192.0.2.10")]]
            for headers in cases:
                self.assertEqual(self.send(service, path, "POST", headers, b"{}")[0], 403)
            self.assertEqual(len(self.fake.queues[service]), 1)

    def test_desk_and_desk_test_keep_real_refusal_and_redact_input(self):
        value = {"hub": "plug", "short": "QA", "name": "Test", "url": "https://example.invalid",
                 "rgb": "123456", "key": "synthetic-test-only"}
        for path in ("/desk", "/desk-test"):
            status, result = self.json_request("nachtlicht", path, "POST", value,
                                               [("X-Nightlight", "1"), ("X-Nightlight-Mode", "erwachsen")])
            self.assertEqual(status, 400)
            self.assertEqual(result["code"], "desk_key_refused")
            self.assertEqual(self.send("nachtlicht", path, "POST", [("X-Nightlight", "1")], b"{}")[0], 403)
        calls = self.json_request("control", "/calls")[1]
        self.assertNotIn(value["key"], json.dumps(calls))
        self.assertFalse(self.fake.n.KEY_DIRECTORY.exists())

    def test_calls_capture_safe_headers_body_and_redact_unknown_query(self):
        self.farbspiel("/api/settings", {"brightness": 45}, [("Authorization", "synthetic-test-only"),
                                                               ("Cookie", "synthetic-test-only")])
        self.send("nachtlicht", "/get?hub=plug&key=synthetic-test-only")
        calls = self.json_request("control", "/calls")[1]
        self.assertNotIn("synthetic-test-only", json.dumps(calls))
        call = calls["calls"][0]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["path"], "/api/settings")
        self.assertEqual(json.loads(call["body"]), {"brightness": 45})
        self.assertIn(["x-farbspiel", "1"], call["headers"])

    def test_control_rejects_malformed_and_cross_origin_requests(self):
        invalid = [{}, {"service": "missing"}, {"service": "farbspiel", "queue": ["not_an_outcome"]},
                   {"service": "nachtlicht", "state": {"lights": {"foreign": {"rgb": "123456", "bri": 1}}}},
                   {"service": "nachtlicht", "state": {"presets": {"plug": [{"id": "nacht"}]}}},
                   {"service": "farbspiel", "queue": [{"outcome": "slow_reply", "seconds": -1}]}]
        for value in invalid:
            self.assertEqual(self.json_request("control", "/control", "POST", value)[0], 400)
        self.assertEqual(self.json_request("control", "/calls", headers=[("Origin", "http://example.invalid")])[0], 403)
        self.assertEqual(self.send("control", "/state", headers=[("Host", "example.invalid")])[0], 403)

    def test_control_rejects_unused_seconds_and_can_replace_queues(self):
        for service, outcomes in (("farbspiel", ("stale", "mqtt_disconnected", "foreign_end", "timer_end", "internal_error")),
                                  ("nachtlicht", ("device_error",))):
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
        for service, handler in (("farbspiel", self.fake.f.Handler), ("nachtlicht", self.fake.n.H)):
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


class SafetyAndContractTests(unittest.TestCase):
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
        for address in ("0.0.0.0", "192.0.2.10", "100.64.0.77", "example.invalid", "::", "::1"):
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
                self.assertNotEqual(fake.controller.state_dir, fake.n.STATE_DIRECTORY)
                for path in (fake.controller.state_dir, fake.n.STATE_DIRECTORY, fake.n.PRESET_FILE,
                             fake.n.SETTINGS_FILE, fake.n.FEED_FILE, fake.n.KEY_DIRECTORY, Path(fake.n.ID_FILE)):
                    self.assertTrue(path.resolve().is_relative_to(root))
                self.assertEqual(fake.n._dev, {})
                self.assertIsNone(fake.n._engine)
                with self.assertRaises(RuntimeError):
                    fake.n.MiIOProtocol.discover("unused")
                with self.assertRaises(RuntimeError):
                    fake.n.MiIOProtocol("unused")
                for entry in (fake.f.MQTT, fake.f.serve, fake.n.serve):
                    with self.assertRaises(RuntimeError):
                        entry()
                self.assertEqual(set(fake.n.HUBS.values()), {"127.0.0.1"})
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
            "nachtlicht": ({"/set", "/get", "/tone", "/stop", "/presets", "/preset", "/apply", "/config",
                            "/settings", "/signal", "/seen", "/signal-test", "/desk", "/desk-test"},
                           {"Host", "Origin", "Sec-Fetch-Site", "X-Nightlight", "X-Nightlight-Mode", "Accept",
                            "Content-Length", "Content-Type", "Transfer-Encoding"}),
        }
        for service, module, real in (("farbspiel", fake.f, fake.f.Handler), ("nachtlicht", fake.n, fake.n.H)):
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
            if service == "nachtlicht":
                self.assertIs(fake.handlers[service]._dispatch, real._dispatch)
        self.assertEqual(fake.n.ACTING_ENDPOINTS, frozenset(("/set", "/tone", "/stop", "/preset", "/apply",
                                                           "/settings", "/seen", "/signal-test", "/desk", "/desk-test")))
        self.assertEqual(fake.f.ALLOWED_HOSTS, frozenset((
            "127.0.0.1", "127.0.0.1:8766", "192.0.2.10", "192.0.2.10:8766",
            "100.64.0.77", "100.64.0.77:8766", "localhost", "localhost:8766",
            "lights-host", "lights-host:8766", "lights.home.arpa", "lights.home.arpa:8766")))
        self.assertEqual(fake.n.ALLOWED_HOSTS, frozenset((
            "127.0.0.1", "127.0.0.1:8765", "192.0.2.10", "192.0.2.10:8765",
            "100.64.0.77", "100.64.0.77:8765", "localhost", "localhost:8765",
            "lights-host", "lights-host:8765", "lights.home.arpa", "lights.home.arpa:8765")))

    def test_disallowed_peer_is_rejected_by_real_and_fake_handlers_in_memory(self):
        probe = MemoryHandlerTests()
        probe.setUp()
        self.addCleanup(probe.doCleanups)
        for service, real in (("farbspiel", probe.fake.f.Handler), ("nachtlicht", probe.fake.n.H)):
            module = probe.fake.f if service == "farbspiel" else probe.fake.n
            self.assertTrue(module.allowed_peer("127.0.0.1"))
            self.assertTrue(module.allowed_peer("::1"))
            for peer in ("203.0.113.8", "8.8.8.8", "invalid"):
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
            ("farbspiel", "host list", '"lights.home.arpa"', '"changed.invalid"'),
            ("nachtlicht", "route", 'url.path == "/get":', 'url.path == "/changed":'),
            ("nachtlicht", "POST get", 'elif self.command != "GET":', 'elif self.command not in ("GET", "POST"):'),
            ("nachtlicht", "acting GET", 'if self.headers.get_all("X-Nightlight", []) != ["1"]:',
             'if self.command != "POST" or self.headers.get_all("X-Nightlight", []) != ["1"]:'),
            ("nachtlicht", "required header", 'get_all("X-Nightlight", [])', 'get_all("X-Changed", [])'),
            ("nachtlicht", "tone .get header", 'elif url.path == "/tone":',
             'elif url.path == "/tone" and self.headers.get("X-New") == "1":'),
            ("nachtlicht", "preset .get header", 'elif url.path == "/preset":',
             'elif url.path == "/preset" and self.headers.get("X-New") == "1":'),
            ("nachtlicht", "settings .get header", 'elif url.path == "/settings":',
             'elif url.path == "/settings" and self.headers.get("X-New") == "1":'),
            ("nachtlicht", "content type", '"application/json; charset=utf-8"', '"text/plain; charset=utf-8"'),
            ("nachtlicht", "host list", '"lights.home.arpa"', '"changed.invalid"'),
        )
        original_loader = lights.load_services
        service_files = {"farbspiel": "farbspiel.py", "nachtlicht": "aqara-nightlight.py"}
        for service, label, old, new in mutations:
            with self.subTest(service=service, mutation=label), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                source_root = root / "hosts/lights-host"
                source_root.mkdir(parents=True)
                for filename in (*service_files.values(), "aqara-nightlight-page.html", "aqara-nightlight-script.cjs"):
                    source = (ROOT / "hosts/lights-host" / filename).read_text()
                    if filename == service_files[service]:
                        self.assertIn(old, source, "mutation target changed; update the proof")
                        source = source.replace(old, new)
                    (source_root / filename).write_text(source)

                def load_mutant(directory):
                    with mock.patch.object(lights, "ROOT", root):
                        return original_loader(directory)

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
        return {'farbspiel': 1, 'nachtlicht': 2, 'control': 3}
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
        self.assertEqual(set(json.loads(result.stdout)), {"farbspiel", "nachtlicht", "control"})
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
        return {'farbspiel': 1, 'nachtlicht': 2, 'control': 3}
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
                    self.assertEqual(set(json.loads(process.stdout.read())), {"farbspiel", "nachtlicht", "control"})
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
                (PermissionError(errno.EPERM, "sandbox"), {"HSB1_LIGHTS_REQUIRE_LOOPBACK": "1"}, PermissionError),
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
                                  (("farbspiel", fake.f), ("nachtlicht", fake.n))}
                ports = fake.start()
                for service, module in (("farbspiel", fake.f), ("nachtlicht", fake.n)):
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
                fake.control({"service": "nachtlicht", "queue": [{"outcome": "connection_refused", "seconds": 30}]})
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
                    and os.environ.get("HSB1_LIGHTS_REQUIRE_LOOPBACK") != "1"):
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
        server = self.fake.servers["nachtlicht"]
        with socket.create_connection((self.fake.bind, self.fake.ports["nachtlicht"]), timeout=3) as idle:
            idle.sendall(request_bytes("POST", "/desk", [("X-Nightlight", "1"),
                          ("X-Nightlight-Mode", "erwachsen"), ("Content-Type", "application/json"),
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

    def test_slow_stream_progress_arrives_before_final_line(self):
        self.queue("nachtlicht", {"outcome": "slow_ndjson", "seconds": .5})
        with socket.create_connection(("127.0.0.1", self.fake.ports["nachtlicht"]), timeout=3) as connection:
            connection.sendall(request_bytes("GET", "/get?hub=plug", [("Accept", "application/x-ndjson")]))
            response = http.client.HTTPResponse(connection)
            response.begin()
            self.assertEqual(json.loads(response.readline()), {"progress": 1, "attempts": 4})
            started = time.monotonic()
            self.assertEqual(json.loads(response.readline())["progress"], 2)
            self.assertGreaterEqual(time.monotonic() - started, .35)
            self.assertTrue(json.loads(response.read().splitlines()[-1])["ok"])

    def test_cli_start_line_sigterm_and_stdin_eof(self):
        check_cli_lifecycle(self, [sys.executable, "-B", str(SCRIPT)], check_ports=True)


if __name__ == "__main__":
    unittest.main()
