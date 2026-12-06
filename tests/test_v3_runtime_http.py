"""Frozen v2 equivalence and enabled v3 over literal loopback HTTP.

Every credential and device in this module is a disposable synthetic fixture.
Only bind EPERM/EACCES may skip TCP; LIGHTYCON_V3_REQUIRE_LOOPBACK=1 forbids it.
"""

from contextlib import ExitStack
from copy import deepcopy
import errno
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading
import time
import types
import unittest
from unittest.mock import patch

from service import farbspiel
from service import v3_runtime as v3
from service.adapters.wled import WledMissingMap
from fakes.ha_fake import FakeHA, FakeHAServer
from fakes.nanoleaf_fake import NanoleafFake
from fakes.wled_fake import MISSING_MAP_RESPONSE, WledFake
import test_v3_runtime as support


class MemorySocket:
    def __init__(self, data):
        self.source, self.output = io.BytesIO(data), io.BytesIO()

    def makefile(self, *args, **kwargs):
        return self.source

    def sendall(self, value):
        self.output.write(value)

    def settimeout(self, seconds):
        pass


def memory_request(module, server, method, path, value=None, *, body=None, operation=None,
                   peer="127.0.0.1", headers=None):
    if body is None:
        body = b"" if value is None else json.dumps(value, separators=(",", ":")).encode()
    headers = "".join(f"{key}: {value}\r\n" for key, value in
                      ([("Host", "127.0.0.1")] if headers is None else headers))
    if method == "POST":
        headers += "X-Farbspiel: 1\r\nContent-Type: application/json\r\nContent-Length: " + str(len(body)) + "\r\n"
        if operation is not None:
            headers += "X-Farbspiel-Op: 0123456789abcdef." + str(operation) + "\r\n"
    request = MemorySocket((f"{method} {path} HTTP/1.1\r\n" + headers + "\r\n").encode() + body)
    with patch.object(module.Handler, "date_time_string", return_value="fixed-date"):
        module.Handler(request, (peer, 12345), server)
    return request.output.getvalue()


class ProductionBoundaryTests(unittest.TestCase):
    def setUp(self):
        files = support.Files()
        self.addCleanup(files.close)
        options = farbspiel.runtime_options({
            "FARBSPIEL_ALLOWED_NETWORKS": "192.0.2.0/24,2001:db8:1::/48",
            "FARBSPIEL_ALLOWED_HOSTS": "lights.example,192.0.2.10",
            "FARBSPIEL_PORT": "18080"})
        self.enterContext(patch.object(farbspiel, "NETWORKS", options["networks"]))
        self.enterContext(patch.object(farbspiel, "ALLOWED_HOSTS", options["hosts"]))
        self.runtime = v3.Runtime(files.config(), producer=farbspiel, allowed_hosts=options["hosts"])
        self.addCleanup(self.runtime.close)
        self.server = types.SimpleNamespace(v3_runtime=self.runtime)

    def reply(self, *, method="GET", peer="192.0.2.20", headers=None):
        headers = [("Host", "lights.example:18080")] if headers is None else headers
        self.counter = getattr(self, "counter", 0) + 1
        raw = memory_request(farbspiel, self.server, method,
            "/api/status" if method == "GET" else "/api/settings",
            None if method == "GET" else dict(contract_version=3, light="strip", round=72),
            operation=self.counter, peer=peer, headers=headers)
        response = http.client.HTTPResponse(MemorySocket(raw))
        response.begin()
        return response.status, json.loads(response.read())

    def test_runtime_boundary_checks_peer_host_origin_and_fetch_without_handler(self):
        host = [("Host", "lights.example:18080")]
        cases = [("192.0.2.20", host, True), ("2001:db8:1::20", host, True),
            ("192.0.2.20", [("host", "LIGHTS.EXAMPLE:18080"),
                ("ORIGIN", "http://lights.example:18080"), ("sec-fetch-site", "same-origin")], True)]
        cases += [(peer, host, False) for peer in
                  ("198.51.100.20", "127.0.0.1", "2001:db8:2::20", "invalid")]
        cases += [("192.0.2.20", headers, False) for headers in (
            [], [("Host", "wrong.example:18080")], [("Host", "lights.example:18081")], host * 2,
            host + [("Origin", "http://wrong.example:18080")],
            host + [("Origin", "https://lights.example:18080")],
            host + [("Sec-Fetch-Site", "cross-site")],
            host + [("Sec-Fetch-Site", "same-site")])]
        for peer, headers, allowed in cases:
            with self.subTest(peer=peer, headers=headers):
                result = self.runtime.api._boundary(dict(peer=peer, headers=headers))
                if allowed:
                    self.assertTrue(result)
                else:
                    self.assertIs(result, False)

    def test_allowed_lan_peer_and_host_port_get_and_post_use_v2_policy(self):
        for peer in ("192.0.2.20", "2001:db8:1::20"):
            for host in ("lights.example", "lights.example:18080", "LIGHTS.EXAMPLE:18080",
                         "192.0.2.10", "192.0.2.10:18080"):
                for method in ("GET", "POST"):
                    with self.subTest(peer=peer, host=host, method=method):
                        code, value = self.reply(method=method, peer=peer, headers=[("Host", host),
                            ("Origin", "http://" + host.lower()), ("Sec-Fetch-Site", "same-origin")])
                        self.assertEqual(code, 200)
                        self.assertEqual(value["contract_version"], 3)

    def test_disallowed_peers_and_host_origin_fetch_rules_match_v2(self):
        for peer in ("198.51.100.20", "127.0.0.1", "2001:db8:2::20", "invalid"):
            for method in ("GET", "POST"):
                with self.subTest(peer=peer, method=method):
                    self.assertEqual(self.reply(method=method, peer=peer), (403, {"error": "bad-request"}))
        invalid = [[], [("Host", "wrong.example:18080")], [("Host", "lights.example:18081")],
            [("Host", "lights.example:18080")] * 2,
            [("Host", "lights.example:18080"), ("Origin", "http://wrong.example:18080")],
            [("Host", "lights.example:18080"), ("Origin", "http://lights.example:18080")] +
                [("Origin", "http://lights.example:18080")],
            [("Host", "lights.example:18080"), ("Sec-Fetch-Site", "cross-site")],
            [("Host", "lights.example:18080"), ("Sec-Fetch-Site", "same-site")],
            [("Host", "lights.example:18080"), ("Sec-Fetch-Site", "none"), ("Sec-Fetch-Site", "none")]]
        for headers in invalid:
            for method in ("GET", "POST"):
                with self.subTest(headers=headers, method=method):
                    self.assertEqual(self.reply(method=method, headers=headers), (403, {"error": "bad-request"}))
        for fetch in ([], [("Sec-Fetch-Site", "none")], [("Sec-Fetch-Site", "same-origin")]):
            self.assertEqual(self.reply(headers=[("Host", "lights.example:18080")] + fetch)[0], 200)

    def test_fake_still_refuses_a_peer_allowed_by_the_production_networks(self):
        from test_api_v3 import fake
        runtime = fake.Runtime()
        self.addCleanup(runtime.close)
        raw = memory_request(fake, types.SimpleNamespace(runtime=runtime), "GET", "/api/status",
                             peer="192.0.2.20")
        response = http.client.HTTPResponse(MemorySocket(raw))
        response.begin()
        self.assertEqual((response.status, json.loads(response.read())), (403, {"error": "bad-request"}))


class FrozenV2Tests(unittest.TestCase):
    def test_every_v2_route_and_mqtt_stream_match_pinned_main_when_switch_off(self):
        # Exact producer bytes from a30acffd:service/farbspiel.py. Keep the
        # original sibling-library resolution, but require no git or history.
        root = Path(__file__).resolve().parents[1]
        baseline = (root / "tests/fixtures/farbspiel-a30acffd.py").read_bytes()
        self.assertEqual(hashlib.sha256(baseline).hexdigest(),
                         "04b1342a5d67ab27f930eeb82d3ea7f467afbd958ae52060a01f58cbfb7e0e80")
        old = types.ModuleType("v3_runtime_baseline")
        old.__file__ = str(root / "service/farbspiel.py")
        exec(compile(baseline, old.__file__, "exec"), old.__dict__)
        from test_farbspiel import Clock, Client
        outputs, streams, files = [], [], []
        # Include every public v2 route plus unknown/new routes, empty Start,
        # all supported methods, static assets and boundary/parse refusals.
        for module in (old, farbspiel):
            state = support.Files()
            self.addCleanup(state.close)
            clock = Clock()
            client = Client(clock)
            controller = module.Controller(client, state.state, clock=clock)
            client.controller = controller
            controller.connection(True)
            server = types.SimpleNamespace(controller=controller, page=b"fixture page", csp="default-src 'none'",
                                           scene=None, scene_etag=None)
            recipe = {key: deepcopy(module.PROGRAM_BY_ID["rainbow"][key]) for key in module.lib.RECIPE_KEYS}
            scene = dict(recipe, name="Reference scene")
            own = "mine-" + "1" * 16
            requests = [("GET", "/", None), ("GET", "/scene.js", None), ("GET", "/api/status", None),
                ("POST", "/api/settings", dict(contract_version=2, round=12)),
                ("POST", "/api/start", {}), ("POST", "/api/stop", dict(look="off")),
                ("POST", "/api/scenes/create", dict(contract_version=2, scene=scene)),
                ("POST", "/api/scenes/update", dict(contract_version=2, id=own, scene=dict(scene, name="Edited"))),
                ("POST", "/api/scenes/override", dict(contract_version=2, id="rainbow", scene=scene)),
                ("POST", "/api/scenes/reset", dict(contract_version=2, id="rainbow")),
                ("POST", "/api/scenes/hide", dict(contract_version=2, id="rainbow")),
                ("POST", "/api/scenes/restore", dict(contract_version=2, id="rainbow")),
                ("POST", "/api/favourites", dict(contract_version=2, favourites=deepcopy(module.FAVOURITES))),
                ("POST", "/api/chosen", dict(contract_version=2, chosen="2")),
                ("POST", "/api/scenes/delete", dict(contract_version=2, id=own))]
            covered = {path for method, path, _ in requests if method == "POST"}
            self.assertEqual(covered, set(module.lib.ROUTES) | {"/api/settings", "/api/start", "/api/stop"})
            for path in sorted(covered | {"/api/lights/strip/layout", "/api/house/status", "/api/capabilities", "/api/status/", "/api/status?version=3"}):
                requests.append(("GET", path, None))
            requests += [(method, "/api/status", None) for method in ("OPTIONS", "HEAD", "PUT", "PATCH", "DELETE", "TRACE")]
            replies = []
            with patch.dict(os.environ, {v3.SWITCH: "0", v3.CONFIG: "/does-not-exist", v3.STATE: "/does-not-exist"}), \
                    patch.object(module.lib.secrets, "token_hex", side_effect=lambda n: "1" * (n * 2)):
                for method, path, value in requests:
                    replies.append(memory_request(module, server, method, path, value))
                    controller.tick()
                    clock.advance(1)
                replies.append(memory_request(module, server, "POST", "/api/start", body=b""))
                replies.append(memory_request(module, server, "POST", "/api/start", body=b"{invalid"))
                controller.tick()
            outputs.append(replies)
            streams.append(client.sent)
            files.append({p.name: p.read_bytes() for p in state.state.iterdir() if p.is_file()})
        self.assertEqual(outputs[0], outputs[1])
        self.assertTrue(streams[0], "comparison must include actual MQTT publications")
        self.assertEqual(streams[0], streams[1])
        self.assertEqual(files[0], files[1])

    def test_off_process_never_imports_v3_or_starts_threads_or_opens_files(self):
        # Run in a fresh interpreter, so imports from this test cannot mask a
        # changed import graph. The original v2 library import is permitted.
        code = '''
import builtins, importlib.util, os, sys, threading
from pathlib import Path
root = Path.cwd()
original = builtins.__import__
def guarded(name, *args, **kwargs):
    if name.startswith("service.v3_runtime") or name.startswith("service.api_v3") or name.startswith("service.adapters"):
        raise AssertionError("v3 import while disabled")
    return original(name, *args, **kwargs)
builtins.__import__ = guarded
before = set(threading.enumerate())
os.environ["FARBSPIEL_V3_ENABLED"] = "0"
spec = importlib.util.spec_from_file_location("producer_off", root / "service/farbspiel.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
assert set(threading.enumerate()) == before
assert not any(name.startswith("service.v3") or name.startswith("service.adapters") for name in sys.modules)
# Stop immediately after options: the v2 path must not consult v3 config/state.
class ReachedV2(Exception): pass
module.runtime_options = lambda: (_ for _ in ()).throw(ReachedV2())
try: module.serve()
except ReachedV2: pass
else: raise AssertionError("did not select v2")
'''
        run = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, timeout=10)
        self.assertEqual(run.returncode, 0, run.stderr.decode())


class DeviceServer:
    """HTTP bridge around existing typed device fakes; no protocol shortcuts."""
    def __init__(self, fake, kind):
        self.fake, self.kind = fake, kind
        self.errors = []

    def handler_class(self):
        fake, kind, errors = self.fake, self.kind, self.errors
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def handle_device(self):
                try:
                    self.device_reply()
                except Exception as error:
                    # ThreadingHTTPServer otherwise logs and swallows these,
                    # turning broken fixtures into misleading client timeouts.
                    errors.append(error)
                    self.send_error(500, "device bridge failed")

            def device_reply(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw) if raw else None
                if kind == "wled":
                    try:
                        value = fake.request(self.command, self.path, body, deadline=v3.clock().mono + 3,
                                             is_current=lambda: True)
                    except WledMissingMap:
                        self.close_connection = True
                        self.wfile.write(MISSING_MAP_RESPONSE)
                        return
                    status, raw = 200, json.dumps(value, separators=(",", ":")).encode()
                else:
                    parts = self.path.split("/")
                    if parts[:3] != ["", "api", "v1"] or len(parts) < 4:
                        raise AssertionError("unexpected Nanoleaf path")
                    if parts[3] == "new":
                        resource, credential = "/api/v1/new", None
                    else:
                        credential = parts[3].encode()
                        resource = "/" + "/".join(parts[4:])
                    reply = fake.request(self.command, resource, credential=credential, body=body,
                                         timeout=3, is_current=lambda: True)
                    status, raw = reply.status, reply.body
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)
            do_GET = do_POST = do_PUT = handle_device
        return Handler

    def check_errors(self):
        if self.errors:
            raise AssertionError("device HTTP bridge failed") from self.errors[0]

    def __enter__(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.handler_class())
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs=dict(poll_interval=.01), daemon=True)
        self.thread.start()
        self.endpoint = dict(address="127.0.0.1", port=self.server.server_port)
        return self

    def __exit__(self, *args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.check_errors()


class DeviceBridgeTests(unittest.TestCase):
    def request(self, bridge, method, path, body=b""):
        request = MemorySocket((f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                                f"Content-Length: {len(body)}\r\n\r\n").encode() + body)
        bridge.handler_class()(request, ("127.0.0.1", 12345), types.SimpleNamespace())
        return request.output.getvalue()

    def test_missing_map_is_the_exact_firmware_shaped_wire_response(self):
        bridge = DeviceServer(WledFake(), "wled")
        for path in ("/ledmap.json", "/ledmap1.json"):
            with self.subTest(path=path):
                self.assertEqual(self.request(bridge, "GET", path), MISSING_MAP_RESPONSE)
        bridge.check_errors()

    def test_successful_wled_reply_remains_json(self):
        fake = WledFake()
        bridge = DeviceServer(fake, "wled")
        response = http.client.HTTPResponse(MemorySocket(self.request(bridge, "GET", "/json/si")))
        response.begin()
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(response.read()), dict(info=fake.info, state=fake.state))
        bridge.check_errors()

    def test_other_fake_errors_answer_500_and_fail_the_bridge_check(self):
        for fault in ("offline", "connect-before-send", "throttle", "timeout-before-write", "timeout-after-write",
                      "unexpected-path"):
            with self.subTest(fault=fault):
                fake = WledFake()
                fake.offline = fault == "offline"
                fake.fault = fault
                bridge = DeviceServer(fake, "wled")
                path = "/unexpected" if fault == "unexpected-path" else "/json/state"
                reply = self.request(bridge, "POST", path, b'{"seg":[{"id":0,"on":false}]}')
                self.assertIn(b" 500 device bridge failed\r\n", reply.split(b"\r\n", 1)[0] + b"\r\n")
                self.assertEqual(len(bridge.errors), 1)
                with self.assertRaisesRegex(AssertionError, "^device HTTP bridge failed$") as failure:
                    bridge.check_errors()
                self.assertIs(failure.exception.__cause__, bridge.errors[0])


class InProcessCompositionTests(unittest.TestCase):
    def test_handler_factory_scheduler_and_existing_three_device_fakes(self):
        """Use real adapters with typed fixtures, even when TCP is unavailable."""
        from service.adapters.home_assistant import HABudget
        from service.adapters.nanoleaf import ControllerLane
        files, clock = support.Files(), support.Clock()
        self.addCleanup(files.close)
        wled, nanoleaf = WledFake(clock=clock), NanoleafFake(clock)
        core = FakeHA(("light.reference",))
        authority = files.root / "nano-authority"
        authority.write_bytes(nanoleaf.load())
        os.chmod(authority, 0o600)
        ha_authority = files.root / "ha-authority"
        ha_authority.write_bytes(b"synthetic-ha-authority")
        os.chmod(ha_authority, 0o600)
        rows = [support.light(listed=True), support.light("panels", "nanoleaf", index=2),
                support.light("strip", "wled", index=3), support.light("via-ha", "wled", route="ha", index=4)]
        rows[1].update(credential_file=str(authority), options=dict(panels=[11, 12]))
        rows[3].update(credential_file=str(ha_authority),
                       ha=dict(entities=["light.reference"], reviewed=True, profile="nanoleaf", user="reference_user"))
        files.value = dict(lights=rows)
        class Binding:
            recovery_profile = None  # synthetic acceptance, no production relaxation proof
            last_attempt = None
            def __init__(self, *args, **kwargs):
                pass
            def __call__(self, *args, **kwargs):
                return wled.request(*args, **kwargs)
        with patch("service.adapters.wled_io.WledHttpBinding", Binding), \
                patch("service.adapters.nanoleaf.SocketHTTPTransport", return_value=nanoleaf), \
                patch("service.adapters.nanoleaf.ControllerLane", side_effect=lambda clock, wait: ControllerLane(clock, clock.advance)), \
                patch("service.adapters.home_assistant.HAHTTPTransport", return_value=core), \
                patch("service.adapters.home_assistant.HABudget", side_effect=lambda **kw: HABudget(**kw, wait=clock.advance)):
            runtime = v3.Runtime(files.config(), producer=farbspiel, clock=clock)
        self.addCleanup(runtime.close)
        runtime.registry.get("strip").adapter.transport._wait = clock.advance
        for _ in range(25):
            for lid in runtime.scheduler.ids:
                runtime.scheduler.work(lid)
            clock.advance(1)
        for lid in ("strip", "panels", "via-ha"):
            self.assertEqual(runtime.registry.get(lid).adapter.truth().state, "ready",
                             (lid, runtime.registry.get(lid).adapter.observe(), runtime.scheduler.errors))
        server = types.SimpleNamespace(v3_runtime=runtime, page=b"fixture", csp="default-src 'none'", scene=None)
        def press(path, value, counter):
            raw = memory_request(farbspiel, server, "POST", path, dict(contract_version=3, **value), operation=counter)
            head, body = raw.split(b"\r\n\r\n", 1)
            return int(head.split()[1]), json.loads(body)
        for counter, lid in enumerate(("strip", "via-ha"), 1):
            self.assertEqual(press("/api/start", dict(light=lid), counter)[0], 200)
            runtime.scheduler.work(lid)
            clock.advance(2)
        self.assertTrue(wled.pixels)
        self.assertTrue(core.calls)
        runtime.scheduler.work("panels")
        effect = runtime.registry.get("panels").adapter.read_effects().items[0].id
        effect_reply = press("/api/effects/play", dict(light="panels", effect=effect), 3)
        self.assertEqual(effect_reply[0], 200, effect_reply[1].get("error"))
        self.assertTrue(nanoleaf.commands)
        status = runtime.api.status()
        self.assertEqual(status["contract_version"], 3)
        self.assertNotIn("light.reference", json.dumps(status))
        self.assertNotIn(str(files.root), json.dumps(status))
        self.assertEqual(press("/api/stop", dict(light="strip", look="off"), 4)[0], 200)
        self.assertFalse(wled.state["on"])
        self.assertEqual(wled.violations, [])
        self.assertEqual(core.violations, 0)
        runtime.close()
        self.assertTrue((files.state / "lights/strip/routes/direct/recovery.json").exists())
        self.assertEqual(runtime.shutdown_errors, 0)


class LoopbackTests(unittest.TestCase):
    def setUp(self):
        probe = socket.socket()
        try:
            probe.bind(("127.0.0.1", 0))
        except OSError as error:
            if error.errno in (errno.EPERM, errno.EACCES) and os.environ.get("LIGHTYCON_V3_REQUIRE_LOOPBACK") != "1":
                self.skipTest("sandbox denies TCP loopback bind; pure runtime checks still run")
            raise
        finally:
            probe.close()
        self.files = support.Files()
        self.addCleanup(self.files.close)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)

    def wait_for(self, predicate, *, seconds=20):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(.05)
        self.fail("loopback runtime did not reach expected state before deadline")

    def test_enabled_host_real_http_wled_nanoleaf_ha_and_safe_shutdown(self):
        wled = WledFake(clock=v3.clock)
        nanoleaf = NanoleafFake(v3.clock)
        wled_server = self.stack.enter_context(DeviceServer(wled, "wled"))
        nano_server = self.stack.enter_context(DeviceServer(nanoleaf, "nanoleaf"))
        core = FakeHA(("light.reference",))
        ha_server = self.stack.enter_context(FakeHAServer(core))
        nano_file = self.files.root / "nano-authority"
        nano_file.write_bytes(nanoleaf.load())
        os.chmod(nano_file, 0o600)
        rows = [support.light(listed=True), support.light("panels", "nanoleaf", index=2),
                support.light("strip", "wled", index=3), support.light("via-ha", "wled", route="ha", index=4)]
        rows[1].update(endpoint=nano_server.endpoint, credential_file=str(nano_file), options=dict(panels=[11, 12]))
        rows[2].update(endpoint=wled_server.endpoint)
        rows[3].update(endpoint=dict(address="127.0.0.1", port=ha_server._server.server_port),
                       credential_file=str(ha_server.token_file.resolve()),
                       ha=dict(entities=["light.reference"], reviewed=True, profile="nanoleaf", user="reference_user"))
        listed = support.light("listed", "wled", listed=True, index=5)
        listed["endpoint"] = deepcopy(wled_server.endpoint)
        rows.append(listed)
        self.files.value = dict(lights=rows)
        host = farbspiel.Server(("127.0.0.1", 0), farbspiel.Handler)
        self.addCleanup(host.server_close)
        authority = "127.0.0.1:" + str(host.server_port)
        self.files.write()
        with patch.object(farbspiel, "ALLOWED_HOSTS", frozenset((authority, "127.0.0.1"))):
            runtime = v3.from_environment(producer=farbspiel, environ=self.files.environ,
                                          allowed_hosts=(authority, "127.0.0.1"))
            self.addCleanup(runtime.close)
            host.v3_runtime, host.page, host.csp, host.scene = runtime, b"fixture", "default-src 'none'", None
            thread = threading.Thread(target=host.serve_forever, kwargs=dict(poll_interval=.01), daemon=True)
            thread.start()
            try:
                runtime.start()
                def call(method, path, value=None, *, extra=()):
                    connection = http.client.HTTPConnection("127.0.0.1", host.server_port, timeout=4)
                    body = None if value is None else json.dumps(value, separators=(",", ":"))
                    headers = {"Host": authority}
                    if method == "POST":
                        headers.update({"Content-Type": "application/json", "X-Farbspiel": "1",
                                        "X-Farbspiel-Op": "0123456789abcdef." + str(call.counter)})
                        call.counter += 1
                    headers.update(extra)
                    connection.request(method, path, body=body, headers=headers)
                    response = connection.getresponse()
                    raw = response.read()
                    result = response.status, dict(response.getheaders()), json.loads(raw) if raw else None
                    connection.close()
                    return result
                call.counter = 1
                self.wait_for(lambda: all(runtime.registry.get(lid).adapter.truth().state == "ready"
                                          for lid in ("strip", "panels", "via-ha")))
                self.wait_for(lambda: bool(runtime.registry.get("panels").adapter.read_effects().items))
                self.wait_for(lambda: runtime.registry.get("strip").adapter.read_layout().status == "ready")
                code, headers, status = call("GET", "/api/status")
                self.assertEqual((code, status["contract_version"]), (200, 3))
                self.assertEqual(headers["X-Lightycon-Library-Durable"], "true")
                self.assertNotIn("light.reference", json.dumps(status))
                self.assertNotIn(str(self.files.root), json.dumps(status))
                self.assertEqual(call("POST", "/api/start", dict(contract_version=3, light="listed"))[::2],
                                 (400, {"error": "listed-only"}))
                for lid in ("strip", "via-ha"):
                    self.assertEqual(call("POST", "/api/start", dict(contract_version=3, light=lid))[0], 200)
                self.wait_for(lambda: bool(wled.pixels) and bool(core.calls))
                effect = runtime.registry.get("panels").adapter.read_effects().items[0].id
                self.assertEqual(call("POST", "/api/effects/play", dict(contract_version=3, light="panels", effect=effect))[0], 200)
                self.assertTrue(nanoleaf.commands)
                self.assertEqual(call("GET", "/__fake/control")[::2], (404, {"error": "bad-request"}))
                self.assertEqual(call("GET", "/api/status?x=1")[::2], (400, {"error": "bad-request"}))
                self.assertEqual(call("GET", "/api/status", extra=(("Origin", "http://example.invalid"),))[::2],
                                 (403, {"error": "bad-request"}))
                self.assertEqual(call("HEAD", "/api/status")[0], 501)
                self.assertEqual(call("POST", "/api/stop", dict(contract_version=3, light="strip", look="off"))[0], 200)
                self.assertFalse(wled.state["on"])
                self.assertEqual(wled.violations, [])
                self.assertEqual(core.violations, 0)
                runtime.close()
                before = len(wled.events), len(core.calls), len(nanoleaf.commands)
                time.sleep(.15)
                self.assertEqual((len(wled.events), len(core.calls), len(nanoleaf.commands)), before)
                self.assertFalse(runtime.scheduler.thread.is_alive())
                self.assertTrue((self.files.state / "lights/strip/routes/direct/recovery.json").exists())
            finally:
                host.shutdown()
                thread.join()

    def test_enabled_standalone_sigterm_exits_cleanly_without_v2_state(self):
        self.files.value = dict(lights=[support.light(listed=True)])
        self.files.write()
        # Reserve a disposable loopback port, then release it for the child.
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        source = {key: value for key, value in os.environ.items()
                  if not key.startswith("FARBSPIEL_") and key != v3.STATE}
        source.update(self.files.environ, FARBSPIEL_PORT=str(port), PYTHONDONTWRITEBYTECODE="1")
        # Known synthetic paths only. No MQTT authority is provisioned or read.
        process = subprocess.Popen([sys.executable, "-B", "service/farbspiel.py"], env=source,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            def listening():
                if process.poll() is not None:
                    return False
                try:
                    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                    connection.request("GET", "/api/status")
                    response = connection.getresponse()
                    value = json.loads(response.read())
                    connection.close()
                    return response.status == 200 and value["contract_version"] == 3
                except OSError:
                    return False
            self.wait_for(listening, seconds=5)
            process.send_signal(signal.SIGTERM)
            out, err = process.communicate(timeout=8)
            self.assertEqual((process.returncode, out, err), (0, b"", b""))
            self.assertFalse((self.files.state / "settings.json").exists())
            self.assertFalse((self.files.state / "lights").exists())
        finally:
            if process.poll() is None:
                process.terminate()
                process.communicate(timeout=8)


if __name__ == "__main__":
    unittest.main()
