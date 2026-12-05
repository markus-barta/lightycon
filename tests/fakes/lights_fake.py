#!/usr/bin/env python3
"""OPS-815: real Farbspiel HTTP handlers with isolated in-memory devices.

Run with Python's stdlib only. See README.md for the control protocol.
"""

import argparse
import copy
import importlib.util
import ipaddress
import json
import os
import queue
import select
import stat
import signal
import socket
import socketserver
import sys
import tempfile
import threading
import time
import types
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[2]
SERVICES = ("farbspiel",)
OUTCOMES = {
    "farbspiel": {"mqtt_disconnected", "foreign_end", "timer_end", "stale",
                  "internal_error", "slow_reply", "connection_refused",
                  "file_fsync_failed", "replace_failed", "directory_fsync_failed"},
}
SAFE_HEADERS = frozenset(("host", "origin", "sec-fetch-site", "content-type",
                          "content-length", "accept", "x-farbspiel", "x-farbspiel-op",
                          "if-none-match"))
SAFE_FIELDS = frozenset(("look", "contract_version", "light", "transition", "plays", "direction",
                         "program", "round", "brightness", "offset", "duration", "end"))
LIBRARY_FAULTS = {"file_fsync_failed", "replace_failed", "directory_fsync_failed"}
_network_guard_installed = False


def network_audit(event, args):
    """Process-wide backstop, including future network paths in real handlers."""
    if event in {"socket.connect", "socket.bind", "socket.sendto", "socket.sendmsg"}:
        address = args[-1]
        host = address[0] if isinstance(address, tuple) and address else None
    elif event in {"socket.getaddrinfo", "socket.gethostbyname"}:
        host = args[0]
    elif event in {"socket.gethostbyaddr", "socket.getnameinfo"}:
        # Even a numeric loopback reverse lookup can reach an external resolver.
        host = None
    else:
        return
    try:
        if not ipaddress.ip_address(host).is_loopback:
            raise ValueError()
    except (ValueError, TypeError):
        # Never include the rejected address, which could come from a request.
        raise PermissionError("lights fake blocks non-loopback traffic and name lookups") from None


def guard_network():
    global _network_guard_installed
    if not _network_guard_installed:
        sys.addaudithook(network_audit)
        _network_guard_installed = True


def guard_environment():
    """Check names/presence only; never resolve, log or use inherited credentials."""
    if any(key.startswith(("MQTT_", "MIIO_", "AQARA_", "FARBSPIEL_", "NIGHTLIGHT_", "LISTEN_"))
           or key in {"STATE_DIRECTORY", "CREDENTIALS_DIRECTORY", "ENCRYPTED_CREDENTIALS_DIRECTORY"}
           for key in os.environ):
        raise ValueError("real service environment is set; use an isolated test environment")


def loopback(address):
    parsed = ipaddress.ip_address(address)
    if parsed.version != 4 or not parsed.is_loopback:
        raise ValueError("bind address must be an IPv4 loopback literal")
    return str(parsed)


def blocked_device(*args, **kwargs):
    raise RuntimeError("real device access disabled in lights fake")


def load_services(contract="2"):
    """Import the real controller with fail-closed MQTT import stubs."""
    mqtt = types.ModuleType("paho.mqtt.client")
    mqtt.Client = blocked_device
    stubs = {"paho": types.ModuleType("paho"), "paho.mqtt": types.ModuleType("paho.mqtt"),
             "paho.mqtt.client": mqtt}
    stubs["paho"].mqtt = stubs["paho.mqtt"]
    stubs["paho.mqtt"].client = mqtt
    missing = object()
    previous = {name: sys.modules.get(name, missing) for name in stubs}
    sys.modules.update(stubs)
    try:
        path = ROOT / ("tests/fakes/v1_1/farbspiel.py" if contract == "1.1" else "service/farbspiel.py")
        spec = importlib.util.spec_from_file_location("fake_farbspiel", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.serve = module.MQTT = blocked_device
        # Explicit documentation-only authorities for testing the real guards.
        options = module.runtime_options({"FARBSPIEL_ALLOWED_HOSTS":
            "127.0.0.1,localhost,192.0.2.10,lights-host,lights.home.arpa"})
        module.ALLOWED_HOSTS = options["hosts"]
        return [module]
    finally:
        for name, value in previous.items():
            if value is missing:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value


def safe_path(path):
    try:
        url = urlsplit(path)
    except ValueError:
        return "<unparsed>"
    return url.path + ("?" + urlencode([(key, value if key in SAFE_FIELDS else "<redacted>")
                                       for key, value in parse_qsl(url.query, keep_blank_values=True)])
                       if url.query else "")


class CapturedBody:
    def __init__(self, source, record, contract="2"):
        self.source, self.record, self.contract = source, record, contract

    def read(self, size=-1):
        body = self.source.read(size)
        try:
            value = json.loads(body)
            safe = isinstance(value, dict) and value.keys() <= SAFE_FIELDS
            if safe:
                self.record["body"] = body.decode()
            elif self.contract == "2" and isinstance(value, dict) and value.keys() <= SAFE_FIELDS | {"scene", "id", "expect", "favourites", "chosen"}:
                # Record structure only; never export scene/favourite names.
                self.record["body"] = json.dumps({
                    key: item if key in {"contract_version", "expect"} and type(item) is int and item >= 0
                    else "<redacted>" for key, item in value.items()})
            else:
                self.record["body"] = "<redacted>"
        except (ValueError, UnicodeError):
            self.record["body"] = "<unparsed>"
        return body

    def __getattr__(self, name):
        return getattr(self.source, name)


class Recording:
    """Leave inherited do_GET/do_POST/guards intact; observe the parsed request."""
    def parse_request(self):
        if not super().parse_request():
            return False
        record = {"service": self.server.service, "method": self.command,
                  "path": safe_path(self.path),
                  "headers": [(key.lower(), value) for key, value in self.headers.items()
                              if key.lower() in SAFE_HEADERS], "body": ""}
        with self.server.suite.lock:
            self.server.suite.calls.append(record)
        self.rfile = CapturedBody(self.rfile, record, self.server.suite.contract)
        self.outcome = None
        self.server.suite.local.handler = self
        return True


class LoopbackServer(ThreadingHTTPServer):
    daemon_threads = False
    allow_reuse_address = True
    allow_reuse_port = False

    def __init__(self, *args, **kwargs):
        self.connections = set()
        self.connection_lock = threading.Lock()
        self.connection_changed = threading.Condition(self.connection_lock)
        self.closing = False
        super().__init__(*args, **kwargs)

    def server_bind(self):
        loopback(self.server_address[0])
        # HTTPServer.server_bind calls getfqdn(), which may send a DNS query.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address

    def get_request(self):
        request, address = super().get_request()
        request.settimeout(2)
        with self.connection_lock:
            if self.closing:
                request.close()
                raise OSError("listener closing")
            self.connections.add(request)
            self.connection_changed.notify_all()
        return request, address

    def close_request(self, request):
        with self.connection_lock:
            self.connections.discard(request)
            self.connection_changed.notify_all()
        super().close_request(request)

    def close_connections(self):
        with self.connection_lock:
            self.closing = True
            for request in self.connections:
                try:
                    request.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                request.close()

    def handle_error(self, request, client_address):
        # No request bodies, arbitrary library exceptions or credentials in logs.
        pass


class Clock:
    def __init__(self):
        self.offset = 0

    def monotonic(self):
        return time.monotonic() + self.offset

    def time(self):
        return time.time() + self.offset


class MemoryMQTT:
    def __init__(self, calls, lock):
        self.calls, self.lock = calls, lock

    def publish(self, topic, payload, **kwargs):
        with self.lock:
            self.calls.append({"service": "farbspiel", "topic": topic, "body": json.loads(payload)})
        return types.SimpleNamespace(rc=0, is_published=lambda: True, wait_for_publish=lambda **_: None)


class ControllerBoundary:
    def __init__(self, suite):
        self.suite = suite

    def __getattr__(self, name):
        if name not in {"status", "configure", "start", "stop", "library_request"}:
            raise AttributeError(name)

        def invoke(*args):
            suite = self.suite
            controller = suite.controller
            operation = None
            if name == "library_request" and len(args) > 2:
                operation = args[2]
            elif name == "start" and args:
                operation = args[0]
            elif len(args) > 1:
                operation = args[1]
            scenario = suite.activate("farbspiel", stale_eligible=name != "status" and operation is not None)
            outcome = scenario["outcome"]
            with suite.actions:
                if outcome == "mqtt_disconnected":
                    controller.connection(False)
                elif outcome in {"foreign_end", "timer_end"}:
                    controller.connection(True)
                    if outcome == "timer_end" and not controller.settings["duration"]:
                        controller.configure({"duration": 15})
                    if not controller.running:
                        controller.start()
                    if outcome == "foreign_end":
                        controller.message(next(iter(suite.f.TOPICS.values())) + "/set", b'{"state":"OFF"}')
                    else:
                        suite.clock.offset += max(0, controller.end_mono - suite.clock.monotonic()) + 1
                elif outcome == "stale":
                    client, number = operation
                    kind = "library" if name == "library_request" else "settings" if name == "configure" else "play"
                    with controller.lock:
                        counters = controller.operations.setdefault(client, {})
                        counters[kind] = max(number, counters.get(kind, 0))
                elif outcome == "internal_error":
                    raise RuntimeError("synthetic internal error")
                if name != "library_request":
                    return getattr(controller, name)(*args)
            # Library disk I/O must not serialize independent fake status/presses.
            return controller.library_request(*args)
        return invoke


class LightsFake:
    def __init__(self, bind="127.0.0.1", farbspiel_port=0, control_port=0, contract="2"):
        guard_environment()
        if contract not in ("1.1", "2"):
            raise ValueError()
        self.contract = contract
        self.bind = loopback(bind)
        guard_network()
        self.stop = threading.Event()
        self.exits = queue.SimpleQueue()
        self.failure = None
        self.local = threading.local()
        self.lock = threading.RLock()
        self.actions = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self.calls, self.device_calls = deque(maxlen=1000), deque(maxlen=1000)
        self.queues = {service: deque() for service in SERVICES}
        self.servers, self.threads, self.refusals = {}, [], {}
        self.ports = dict(farbspiel=farbspiel_port, control=control_port)
        self.temporary = tempfile.TemporaryDirectory(prefix="lightycon-fake-")
        try:
            root = Path(self.temporary.name)
            farbspiel_root = root / "farbspiel"
            farbspiel_root.mkdir()
            self.f, = load_services(contract)
            self.clock = Clock()
            self.controller = self.f.Controller(MemoryMQTT(self.device_calls, self.lock), farbspiel_root, clock=self.clock)
            if contract == "2":
                suite = self
                class FaultStore(self.f.lib.SnapshotStore):
                    def fail(store, outcome):
                        handler = getattr(suite.local, "handler", None)
                        scenario = handler.outcome if handler is not None else None
                        if scenario and scenario["outcome"] == outcome and not scenario.get("storage_failed"):
                            scenario["storage_failed"] = True
                            raise OSError("synthetic storage failure")

                    def _sync(store, fd):
                        store.fail("directory_fsync_failed" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file_fsync_failed")
                        super()._sync(fd)

                    def _replace(store, *args, **kwargs):
                        store.fail("replace_failed")
                        super()._replace(*args, **kwargs)

                self.controller.store = FaultStore(farbspiel_root)
                self.controller.library.store = self.controller.store
            self.controller.connection(True)

            class Farbspiel(Recording, self.f.Handler):
                pass

            self.handlers = {"farbspiel": Farbspiel, "control": Control}
            self.page, self.csp = self.f.load_page(ROOT / (
                "tests/fakes/v1_1/farbspiel-page.html" if contract == "1.1" else "service/farbspiel-page.html"))
            real_tick = self.controller.tick

            def observed_tick():
                try:
                    real_tick()
                finally:
                    with self.changed:
                        self.changed.notify_all()

            self.controller.tick = observed_tick
            self.controller.start_worker()
        except BaseException:
            self.temporary.cleanup()
            raise

    def activate(self, service, *, stale_eligible=False):
        handler = getattr(self.local, "handler", None)
        if handler is None:
            return {"outcome": "normal", "seconds": 0}
        if handler.outcome is None:
            with self.lock:
                queue = self.queues[service]
                if queue and queue[0]["outcome"] == "stale" and not stale_eligible:
                    return {"outcome": "normal", "seconds": 0}
                handler.outcome = queue.popleft() if queue else {"outcome": "normal", "seconds": 0}
            if handler.outcome["outcome"] == "slow_reply":
                self.stop.wait(handler.outcome["seconds"])
        return handler.outcome


    def _listen(self, service):
        server = LoopbackServer((self.bind, self.ports[service]), self.handlers[service])
        server.service, server.suite = service, self
        if service == "farbspiel":
            server.controller = ControllerBoundary(self)
            server.page, server.csp = self.page, self.csp
            # No downloaded three.js bundle: retain the real optional-asset 404.
            server.scene = server.scene_etag = None
        self.ports[service] = server.server_port
        self.servers[service] = server
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        thread.start()
        self.threads.append(thread)

    def start(self):
        try:
            for service in (*SERVICES, "control"):
                self._listen(service)
                if service in SERVICES:
                    module = self.f
                    # Preserve every explicit fixture Host and map its selected test port.
                    hosts = {host for host in module.ALLOWED_HOSTS if ":" not in host}
                    module.ALLOWED_HOSTS |= frozenset(f"{host}:{self.ports[service]}" for host in hosts)
            return self.ports.copy()
        except BaseException:
            self.close()
            raise

    def refuse(self, service, seconds, server):
        """Close the listener before acknowledging control; rebind the same port."""
        server.close_connections()
        server.shutdown()
        server.server_close()

        def resume():
            if self.stop.wait(seconds):
                return
            with self.lock:
                if not self.stop.is_set():
                    try:
                        self._listen(service)
                    except OSError:
                        self.failure = "could not reopen " + service + " listener on its selected port"
                        self.stop.set()
                        self.exits.put("failure")
                    finally:
                        self.changed.notify_all()
        thread = threading.Thread(target=resume, daemon=True)
        self.refusals[service] = thread
        thread.start()

    def control(self, value):
        if (not isinstance(value, dict)
                or not value.keys() <= {"service", "state", "queue", "clear_calls", "clear_queue"}
                or any(type(value.get(key, False)) is not bool for key in ("clear_calls", "clear_queue"))):
            raise ValueError()
        service = value.get("service")
        if service not in SERVICES:
            raise ValueError()
        state, queue = value.get("state", {}), value.get("queue", [])
        if not isinstance(state, dict) or not isinstance(queue, list) or len(queue) > 100:
            raise ValueError()
        prepared = []
        for entry in queue:
            entry = {"outcome": entry} if isinstance(entry, str) else entry
            if not isinstance(entry, dict) or not entry.keys() <= {"outcome", "seconds"}:
                raise ValueError()
            outcome = entry.get("outcome")
            timed = {"slow_reply", "connection_refused"}
            seconds = entry.get("seconds", .1 if outcome in timed else 0)
            if (outcome not in OUTCOMES[service] or (self.contract == "1.1" and outcome in LIBRARY_FAULTS)) or type(seconds) not in (int, float):
                raise ValueError()
            if (outcome in timed and not 0 < seconds <= 30) or (outcome not in timed and "seconds" in entry):
                raise ValueError()
            scenario = {"outcome": outcome, "seconds": seconds}
            prepared.append(scenario)
        refused = any(entry["outcome"] == "connection_refused" for entry in prepared)
        if refused and len(prepared) != 1:
            raise ValueError()
        if service == "farbspiel":
            settings = state.get("settings", {})
            settings_valid = self.f.valid_settings(settings)
            if self.contract == "2":
                with self.controller.lock:
                    visible = self.controller.library.view()["programs"]
                    versioned = isinstance(settings, dict) and settings.get("contract_version") == 2
                    known = {p["id"]: p for p in visible if versioned or p["group"] != "mine"}
                    settings_valid = self.f.valid_settings(settings, programs=known)
            if (not state.keys() <= {"settings", "mqtt", "running", "lamps"}
                    or not isinstance(settings, dict) or not settings_valid
                    or state.get("mqtt", "connected") not in {"connected", "disconnected"}
                    or type(state.get("running", False)) is not bool):
                raise ValueError()
            lamps = state.get("lamps", {})
            if (not isinstance(lamps, dict) or not lamps.keys() <= self.f.TOPICS.keys()
                    or any(v not in {"online", "offline", "unknown"} for v in lamps.values())):
                raise ValueError()
            if state.get("running") and state.get("mqtt", "connected") == "disconnected":
                raise ValueError()
        with self.actions, self.lock:
            if refused and service not in self.servers:
                raise ValueError()
            if (0 if value.get("clear_queue") else len(self.queues[service])) + len(prepared) > 100:
                raise ValueError()
            if service == "farbspiel" and "running" in state:
                with self.controller.lock:
                    connected = state.get("mqtt", "connected" if self.controller.connected else "disconnected")
                    if connected == "disconnected" or self.controller.closing:
                        raise ValueError()
            if value.get("clear_calls"):
                self.calls.clear()
                self.device_calls.clear()
            if service == "farbspiel":
                if "settings" in state:
                    self.controller.configure(state["settings"])
                if "mqtt" in state:
                    self.controller.connection(state["mqtt"] == "connected")
                if "running" in state:
                    if state["running"]:
                        self.controller.start()
                    else:
                        self.controller.stop(self.controller.settings["end"])
                with self.controller.lock:
                    self.controller.lamps.update(lamps)
            if value.get("clear_queue"):
                self.queues[service].clear()
            if refused:
                refused_server = self.servers.pop(service)
            else:
                self.queues[service].extend(prepared)
        if refused:
            self.refuse(service, prepared[0]["seconds"], refused_server)
        return {"ok": True}

    def snapshot(self):
        with self.lock:
            return {"farbspiel": self.controller.status(),
                    "queues": {service: list(queue) for service, queue in self.queues.items()}}

    def close(self):
        self.stop.set()
        self.exits.put("stop")
        with self.lock:
            servers = list(self.servers.values())
            self.servers.clear()
        for server in servers:
            server.close_connections()
        for server in servers:
            server.shutdown()
            server.server_close()
        for thread in self.threads + list(self.refusals.values()):
            thread.join(timeout=2)
        # Keep the real worker, but no shutdown look is needed for memory devices.
        self.controller.connection(False)
        with self.controller.lock:
            self.controller.closing = True
        self.controller.wake.set()
        self.controller.thread.join(timeout=3)
        self.temporary.cleanup()


class Control(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.respond()

    def do_POST(self):
        self.respond()

    def respond(self):
        suite = self.server.suite
        hosts = self.headers.get_all("Host", [])
        if (len(hosts) != 1 or hosts[0] not in {f"{suite.bind}:{self.server.server_port}",
                                              f"localhost:{self.server.server_port}"}
                or self.headers.get_all("Origin", [])
                or self.headers.get_all("Sec-Fetch-Site", []) not in ([], ["none"])):
            self.reply({"error": "forbidden"}, 403)
            return
        try:
            if self.command == "GET" and self.path == "/calls":
                with suite.lock:
                    calls = copy.deepcopy({"calls": list(suite.calls), "device_calls": list(suite.device_calls)})
                self.reply(calls)
            elif self.command == "GET" and self.path == "/state":
                self.reply(suite.snapshot())
            elif self.command == "POST" and self.path == "/control":
                lengths = self.headers.get_all("Content-Length", [])
                if (self.headers.get_all("Content-Type", []) != ["application/json"]
                        or self.headers.get_all("Transfer-Encoding", []) or len(lengths) != 1
                        or not lengths[0].isdigit() or not 0 < int(lengths[0]) <= 65536):
                    raise ValueError()
                self.reply(suite.control(json.loads(self.rfile.read(int(lengths[0])))))
            else:
                self.reply({"error": "not_found"}, 404)
        except (ValueError, TypeError, KeyError, ConnectionError):
            self.reply({"error": "bad_control"}, 400)

    def reply(self, value, status=200):
        body = json.dumps(value, allow_nan=False).encode()
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", default="127.0.0.1", type=loopback)
    parser.add_argument("--contract", choices=("1.1", "2"), default="2")
    for service in (*SERVICES, "control"):
        parser.add_argument("--" + service + "-port", type=int, default=0)
    args = parser.parse_args(argv)
    if any(not 0 <= getattr(args, service + "_port") <= 65535 for service in (*SERVICES, "control")):
        parser.error("ports must be between 0 and 65535")
    try:
        fake = LightsFake(**vars(args))
        watcher = None
        try:
            # SimpleQueue.put is reentrant in CPython; Event.set is not.
            signal.signal(signal.SIGTERM, lambda *_: fake.exits.put("signal"))
            signal.signal(signal.SIGINT, lambda *_: fake.exits.put("signal"))
            ports = fake.start()
            print(json.dumps(ports), flush=True)

            def stdin_eof():
                try:
                    if sys.stdin is None:
                        return
                    descriptor = sys.stdin.fileno()
                    while not fake.stop.is_set():
                        readable, _, _ = select.select([descriptor], [], [], .1)
                        if readable and not os.read(descriptor, 4096):
                            return
                except (OSError, ValueError):
                    pass
                finally:
                    fake.exits.put("EOF")
            watcher = threading.Thread(target=stdin_eof, daemon=True)
            watcher.start()
            # A process signal can land on a worker while the main thread is
            # blocked in get(). Bound the wait so pending Python handlers run.
            while True:
                try:
                    fake.exits.get(timeout=.1)
                    break
                except queue.Empty:
                    pass
        finally:
            fake.close()
            if watcher is not None:
                watcher.join(timeout=1)
        if fake.failure:
            print("lightycon fake: " + fake.failure, file=sys.stderr)
            return 2
    except (OSError, ValueError):
        print("lightycon fake: refused environment, configuration or listener", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
