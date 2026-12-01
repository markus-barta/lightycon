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
import socket
import subprocess
import sys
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


def check_cli_lifecycle(case, command, *, check_ports):
    for shutdown in ("SIGTERM", "EOF"):
        process = subprocess.Popen(command, env={}, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                case.assertTrue(selector.select(timeout=5), "missing startup JSON")
            ports = json.loads(process.stdout.readline())
            case.assertEqual(set(ports), {"farbspiel", "nachtlicht", "control"})
            case.assertEqual(len(set(ports.values())), 3)
            case.assertIsNone(process.poll())
            if shutdown == "SIGTERM":
                process.terminate()
            else:
                process.stdin.close()
            case.assertEqual(process.wait(timeout=5), 0)
            case.assertEqual(process.stdout.read(), b"")
            case.assertEqual(process.stderr.read(), b"")
            if check_ports:
                for port in ports.values():
                    with case.assertRaises(ConnectionRefusedError):
                        socket.create_connection(("127.0.0.1", port), timeout=1)
        finally:
            if process.poll() is None:
                process.terminate()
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
    def test_pages_and_status_send_no_device_commands(self):
        self.control("farbspiel", state={"running": True}, clear_calls=True)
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

    def test_farbspiel_queued_errors_and_real_stale_operation(self):
        self.queue("farbspiel", "stale", "internal_error")
        self.assertEqual(self.farbspiel("/api/start"), (409, {"error": "stale"}))
        self.assertEqual(self.farbspiel("/api/start"), (500, {"error": "internal"}))
        headers = [("X-Farbspiel-Op", "0123456789abcdef.1")]
        self.assertEqual(self.farbspiel("/api/start", headers=headers)[0], 200)
        self.assertEqual(self.farbspiel("/api/start", headers=headers), (409, {"error": "stale"}))

    def test_farbspiel_slow_reply(self):
        self.queue("farbspiel", {"outcome": "slow_reply", "seconds": .05})
        started = time.monotonic()
        self.assertEqual(self.json_request("farbspiel", "/api/status")[0], 200)
        self.assertGreaterEqual(time.monotonic() - started, .045)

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
        self.queue("nachtlicht", {"outcome": "slow_reply", "seconds": .05})
        started = time.monotonic()
        self.assertTrue(self.json_request("nachtlicht", "/get?hub=plug")[1]["ok"])
        self.assertGreaterEqual(time.monotonic() - started, .045)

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
        self.queue("nachtlicht", "timeout")
        status, _, body = self.send("nachtlicht", "/get?hub=plug", headers=[("Accept", "application/x-ndjson")])
        self.assertEqual(status, 200)
        lines = [json.loads(line) for line in body.splitlines()]
        self.assertEqual([line["progress"] for line in lines[:-1]], [1, 2, 3, 4])
        self.assertEqual(lines[-1]["code"], "hub_unavailable")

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

    def test_contract_matches_bare_real_handlers(self):
        cases = {
            "farbspiel": [("GET", path, (), None) for path in ("/", "/scene.js", "/api/status", "/missing")] + [
                ("POST", path, headers, b"{}") for path in ("/api/settings", "/api/start", "/api/stop")
                for headers in ((), (("X-Farbspiel", "1"),), (("X-Farbspiel", "1"), ("Content-Type", "application/json")))],
            "nachtlicht": [(method, path, headers, None) for path in
                           ("/", "/get?hub=plug", "/presets", "/config", "/signal?hub=round", "/seen?hub=plug",
                            "/set?hub=plug&rgb=123456&bri=1", "/tone?hub=plug&id=0&vol=0", "/stop?hub=plug",
                            "/preset?hub=plug&id=nacht&name=Test", "/apply?hub=plug&preset=nacht",
                            "/settings?hub=plug", "/signal-test?hub=plug&rule=idle", "/desk", "/desk-test", "/missing")
                           for method in ("GET", "POST") for headers in ((), (("X-Nightlight", "1"),))],
        }
        for service, handler in (("farbspiel", self.fake.f.Handler), ("nachtlicht", self.fake.n.H)):
            cases[service] += [(method, "/", (), None) for method in ("OPTIONS", "HEAD", "PUT")]
            cases[service] += [("GET", "/", ((header, value),), None) for header, value in
                               (("Host", "example.invalid"), ("Origin", "http://example.invalid"), ("Sec-Fetch-Site", "cross-site"))]
            for method, path, headers, body in cases[service]:
                with self.subTest(service=service, method=method, path=path, headers=headers):
                    data = request_bytes(method, path, headers, body)
                    fake, real = self.raw(service, data), self.raw(service, data, handler=handler)
                    self.assertEqual(fake[0], real[0])
                    self.assertEqual(fake[1].get("Content-Type"), real[1].get("Content-Type"))
                    self.assertEqual(fake[1].get("Allow"), real[1].get("Allow"))

class MemoryHandlerTests(Outcomes, unittest.TestCase):
    def setUp(self):
        self.fake = lights.LightsFake()
        self.addCleanup(self.fake.close)

    def raw(self, service, data, handler=None):
        server = types.SimpleNamespace(suite=self.fake, service=service, server_port=self.fake.ports[service],
                                       controller=lights.ControllerBoundary(self.fake), page=self.fake.page,
                                       csp=self.fake.csp, scene=None, scene_etag=None)
        connection = MemorySocket(data)
        (handler or self.fake.handlers[service])(connection, ("127.0.0.1", 12345), server)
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
        for address in ("0.0.0.0", "192.0.2.10", "100.64.0.77", "example.invalid", "::", "::1"):
            with self.subTest(address=address), mock.patch.object(lights.tempfile, "TemporaryDirectory") as temporary:
                with self.assertRaises(ValueError):
                    lights.LightsFake(bind=address)
                temporary.assert_not_called()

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
            headers = {node.args[0].value for tree_part in (handler, guard) for node in ast.walk(tree_part)
                       if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                       and node.func.attr == "get_all" and node.args and isinstance(node.args[0], ast.Constant)}
            self.assertEqual((routes, headers), expected[service])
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
import importlib.util, sys, threading
spec = importlib.util.spec_from_file_location('lights', sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
class NoListeners:
    def __init__(self, **kwargs):
        self.stop = threading.Event()
    def start(self):
        return {'farbspiel': 1, 'nachtlicht': 2, 'control': 3}
    def close(self):
        self.stop.set()
module.LightsFake = NoListeners
raise SystemExit(module.main([]))
"""
        check_cli_lifecycle(self, [sys.executable, "-S", "-B", "-c", source, str(SCRIPT)], check_ports=False)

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
        server = self.fake.servers[service]
        original = server.RequestHandlerClass
        if handler is not None:
            server.RequestHandlerClass = handler
        try:
            with socket.create_connection(("127.0.0.1", self.fake.ports[service]), timeout=3) as connection:
                connection.sendall(data)
                response = http.client.HTTPResponse(connection, method=data.split(b" ", 1)[0].decode())
                response.begin()
                return decoded(response)
        finally:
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
            self.queue(service, {"outcome": "connection_refused", "seconds": .2})
            with self.assertRaises(ConnectionRefusedError):
                self.send(service, "/")
            self.assertEqual(self.json_request("control", "/state")[0], 200)
            deadline = time.monotonic() + 3
            while True:
                try:
                    self.assertEqual(self.send(service, "/")[0], 200)
                    break
                except ConnectionRefusedError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(.01)
            self.assertEqual(self.fake.ports[service], port)

    def test_slow_stream_progress_arrives_before_final_line(self):
        self.queue("nachtlicht", {"outcome": "slow_ndjson", "seconds": .06})
        with socket.create_connection(("127.0.0.1", self.fake.ports["nachtlicht"]), timeout=3) as connection:
            connection.sendall(request_bytes("GET", "/get?hub=plug", [("Accept", "application/x-ndjson")]))
            response = http.client.HTTPResponse(connection)
            response.begin()
            self.assertEqual(json.loads(response.readline()), {"progress": 1, "attempts": 4})
            started = time.monotonic()
            self.assertEqual(json.loads(response.readline())["progress"], 2)
            self.assertGreaterEqual(time.monotonic() - started, .045)
            self.assertTrue(json.loads(response.read().splitlines()[-1])["ok"])

    def test_cli_start_line_sigterm_and_stdin_eof(self):
        check_cli_lifecycle(self, [sys.executable, "-B", str(SCRIPT)], check_ports=True)


if __name__ == "__main__":
    unittest.main()
