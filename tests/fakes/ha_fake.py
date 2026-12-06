"""Loopback HA REST/WebSocket fake; no real authorities or device access.

The protocol server independently enforces the closed call table. Only typed
ordinal calls are recorded; authentication messages and raw headers are not.
FakeHA is also an injected HAIO for deterministic clock/failure/race tests.
"""

import base64
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import socket
import struct
import tempfile
import threading

from service.adapters.base import AdapterError, MAX_RESPONSE_BYTES
from service.adapters.home_assistant import HAHTTPTransport, HTTPReply
from service.adapters.base import Moment
from service.adapters.ha_profiles import HARecoveryProfile
from service.adapters.ha_recovery import empty_journal, HADeviceEvidence


SYNTHETIC_PROFILE = HARecoveryProfile("synthetic", "fixture-v1", "fixture", 0, 1, 1, 0, 0, 3, 60, True)


class MemoryRecoveryStore:
    def __init__(self):
        self.value = empty_journal()

    def load(self):
        return deepcopy(self.value)

    def save(self, value):
        # Exercise the production journal's JSON boundary, including Moments.
        self.value = json.loads(json.dumps(value, allow_nan=False))


@dataclass(frozen=True)
class Call:
    service: str
    points: tuple[str, ...]
    fields: dict


class ImmediateBudget:
    """Zero-latency injected transport for the reusable boundary mixin only.

    Separate tests exercise real HABudget admission with virtual waiting.
    """
    def perform(self, operation, *, deadline, is_current, **kwargs):
        if not is_current():
            raise AdapterError("deadline-exceeded")
        return operation(3)


class FakeHA:
    def __init__(self, entities=("light.reference_0",), guard=None):
        self._entities, self._guard = tuple(entities), guard
        self._states = {entity: dict(entity_id=entity, state="on", attributes=dict(
            supported_color_modes=["hs", "rgb", "color_temp"], supported_features=36,
            min_color_temp_kelvin=2000, max_color_temp_kelvin=6536,
            effect_list=["Reference"], effect=None, brightness=204,
            color_mode="hs", hs_color=[0, 0])) for entity in entities}
        if guard:
            self._states[guard] = dict(entity_id=guard, state="off", attributes={})
        fields = {key: {} for key in ("brightness_pct", "transition", "rgb_color", "color_temp_kelvin", "effect")}
        fields["additional_fields"] = dict(collapsed=True, fields={"hs_color": {}})
        self.services = [dict(domain="light", services=dict(turn_on=dict(fields=fields),
                            turn_off=dict(fields={"transition": {}}))),
                         dict(domain="script", services=dict(turn_on=dict(fields={})))]
        self.calls, self.reads, self.ws_commands = [], [], []
        self.auth_attempts = self.violations = 0
        self.offline = self.unauthorized = False
        self.status = 200
        self.retry_after = None
        self.before = self.after = None
        self.events = []
        self.filtered_supported = True
        self.bad_filter = False
        self._subscription = None
        self._wire = None
        self._initial = None
        self.echoes = True
        self.admin = False
        self._context_number = 0
        self.profile = SYNTHETIC_PROFILE
        self.clock = None
        self.guard_reads = []
        self.push_after_reply = False
        self._deferred = []
        self._emitted = {}
        self.recovery_store = MemoryRecoveryStore()
        self.qualifying_reports = False
        self.realistic_off = False
        self.brightness_cap = 255
        self._on_attributes = {e: deepcopy(s["attributes"]) for e, s in self._states.items()}

    def _off_attributes(self, entity):
        state = self._states[entity]
        if self.realistic_off and entity in self._entities and state["state"] == "off":
            attrs = state["attributes"]
            if attrs.get("color_mode") is not None:
                self._on_attributes[entity] = deepcopy(attrs)
            attrs.update(color_mode=None, brightness=None, effect=None)

    def observe_recovery(self, *, epoch, binding, profile, after, deadline, is_current):
        if (not self.qualifying_reports or self.clock is None or not is_current()
                or not after <= self.clock().mono < deadline):
            return None
        return HADeviceEvidence(epoch, binding, profile.version, self.clock(), self.clock(),
                                {e: deepcopy(self._states[e]) for e in self._entities})

    def read_guard(self, *, deadline, is_current):
        if self.clock is None or not is_current() or self.clock().mono >= deadline:
            raise AdapterError("sync-unknown")
        self.guard_reads.append(self.clock().mono)
        raw = self._states.get(self._guard, {})
        if raw.get("state") not in ("on", "off"):
            raise AdapterError("sync-unknown")
        return raw["state"] == "on", self.clock(), True

    def state(self, index, **attributes):
        """Private test configuration, no control request or call capture."""
        self._states[self._entities[index]]["attributes"].update(deepcopy(attributes))

    def availability(self, index, state):
        self._states[self._entities[index]]["state"] = state
        self._off_attributes(self._entities[index])

    def _error(self, status=400):
        self.violations += 1
        return HTTPReply(status)

    def http(self, method, path, body, timeout):
        if self.before:
            self.before(method, path, body)
        if self.offline:
            from service.adapters.home_assistant import HARequestError
            raise HARequestError("device-unreachable", "not-sent")
        if self.unauthorized:
            return HTTPReply(401)
        if self.status != 200:
            return HTTPReply(self.status, retry_after=self.retry_after)
        if method == "GET" and body is None:
            if path == "/api/":
                self.reads.append(("health",))
                return HTTPReply(200, {"message": "API running."})
            if path == "/api/services":
                self.reads.append(("services",))
                return HTTPReply(200, deepcopy(self.services))
            for index, entity in enumerate((*self._entities, *((self._guard,) if self._guard else ()))):
                if path == "/api/states/" + entity:
                    self._off_attributes(entity)
                    self.reads.append(("state", f"entity:{index}" if entity != self._guard else "guard"))
                    return HTTPReply(200, deepcopy(self._states[entity]))
            return self._error(404)
        if method != "POST" or path not in ("/api/services/light/turn_on", "/api/services/light/turn_off"):
            return self._error(404)
        service = path.rsplit("/", 1)[1]
        if not isinstance(body, dict):
            return self._error()
        selected = body.get("entity_id")
        if (not isinstance(selected, list) or not selected or any(not isinstance(e, str) for e in selected)
                or len(set(selected)) != len(selected) or any(e not in self._entities for e in selected)):
            return self._error()
        allowed = {"entity_id", "transition"}
        colours = {"hs_color", "rgb_color", "color_temp_kelvin", "effect"}
        if service == "turn_on":
            allowed |= colours | {"brightness_pct"}
        if body.keys() - allowed or len(body.keys() & colours) > 1:
            return self._error()
        for key, maximum in (("brightness_pct", 100), ("transition", 3600)):
            if key in body and (type(body[key]) not in (int, float) or not math.isfinite(body[key]) or not 0 <= body[key] <= maximum):
                return self._error()
        for key, limits in (("hs_color", (359.999999, 100)), ("rgb_color", (255, 255, 255))):
            values = body.get(key)
            if key in body and (not isinstance(values, list) or len(values) != len(limits)
                    or any(type(v) not in (int, float) or not math.isfinite(v) or not 0 <= v <= m
                           for v, m in zip(values, limits))):
                return self._error()
        if "effect" in body and any(body["effect"] not in self._states[e]["attributes"].get("effect_list", ()) for e in selected):
            return self._error()
        if "color_temp_kelvin" in body and (type(body["color_temp_kelvin"]) is not int or not 2000 <= body["color_temp_kelvin"] <= 6536):
            return self._error()
        fields = {key: deepcopy(value) for key, value in body.items() if key != "entity_id"}
        self.calls.append(Call(service, tuple(f"entity:{self._entities.index(e)}" for e in selected), fields))
        changed = []
        if self.echoes:
            self._context_number += 1
            context = dict(id=f"reference_{self._context_number}", parent_id=None, user_id="reference_user")
            for entity in selected:
                state = self._states[entity]
                if state["state"] == "off" and service == "turn_on":
                    for key in ("color_mode", "brightness", "effect"):
                        if state["attributes"].get(key) is None:
                            state["attributes"][key] = deepcopy(self._on_attributes[entity].get(key))
                if state["state"] == "on" and service == "turn_off":
                    self._on_attributes[entity] = deepcopy(state["attributes"])
                state["state"] = "on" if service == "turn_on" else "off"
                state["context"] = context
                for key in ("hs_color", "rgb_color", "color_temp_kelvin", "effect"):
                    if key in fields:
                        state["attributes"][key] = deepcopy(fields[key])
                if "brightness_pct" in fields:
                    state["attributes"]["brightness"] = min(self.brightness_cap, round(fields["brightness_pct"] * 255 / 100))
                self._off_attributes(entity)
                changed.append(deepcopy(state))
                if self.push_after_reply:
                    self._deferred.append((entity, deepcopy(state)))
                else:
                    self.emit(entity=entity, state=deepcopy(state))
        if self.after:
            self.after(method, path, body)
        # HA context-linked optimistic echoes are NOT physical observations.
        return HTTPReply(200, [] if self.push_after_reply else changed)

    def flush_push(self):
        queued, self._deferred = self._deferred, []
        for entity, state in queued:
            self.emit(entity=entity, state=state)

    def websocket(self, timeout):
        self.auth_attempts += 1
        if self.offline or self.unauthorized:
            raise AdapterError("needs-secret" if self.unauthorized else "device-unreachable")
        self._wire = _MemoryWire(self)
        return self._wire

    def _ws_command(self, command):
        kind, sid = command.get("type"), command.get("id")
        if type(sid) is not int or sid < 1:
            self.violations += 1
            return dict(id=sid, type="result", success=False, error={"code": "invalid_format"})
        if kind == "subscribe_entities" and set(command) == {"id", "type", "entity_ids"}:
            selected = command["entity_ids"]
            allowed = self._entities + ((self._guard,) if self._guard else ())
            good = (isinstance(selected, list) and bool(selected)
                    and all(isinstance(e, str) and e in allowed for e in selected)
                    and len(set(selected)) == len(selected))
            if good:
                points = tuple(f"entity:{self._entities.index(e)}" if e in self._entities else "guard" for e in selected)
                self.ws_commands.append(("subscribe_entities", points))
                if self.filtered_supported:
                    self._subscription = (sid, tuple(selected))
                    self._initial = dict(id=sid, type="event", event={"a": {
                        e: dict(s=self._states[e]["state"], a=deepcopy(self._states[e]["attributes"]),
                                c=self._states[e].get("context", {})) for e in selected}})
                    self._emitted = {e: deepcopy(self._states[e]) for e in selected}
                    result = {"entity_ids": ["*"]} if self.bad_filter else None
                    return dict(id=sid, type="result", success=True, result=result)
                return dict(id=sid, type="result", success=False, error={"code": "unauthorized"})
        elif kind == "unsubscribe_events" and set(command) == {"id", "type", "subscription"}:
            if self._subscription and command["subscription"] == self._subscription[0]:
                self.ws_commands.append(("unsubscribe_events",))
                self._subscription = None
                return dict(id=sid, type="result", success=True, result=None)
        elif kind == "ping" and set(command) == {"id", "type"}:
            self.ws_commands.append(("ping",))
            return dict(id=sid, type="pong")
        self.violations += 1
        return dict(id=sid, type="result", success=False, error={"code": "invalid_format"})

    def emit(self, index=0, *, state=None, entity=None, subscription=None, unsafe=False):
        entity = entity or self._entities[index]
        if state is None:
            state = deepcopy(self._states.get(entity, dict(entity_id=entity, state="off", attributes={})))
            self._context_number += 1
            state["context"] = dict(id=f"foreign_{self._context_number}")
        if not self._subscription:
            return
        sid, selected = self._subscription
        if not unsafe and entity not in selected:
            return
        # An injected contradictory identity is represented as an unbound add;
        # real compressed messages carry identity only as the dictionary key.
        key = state.get("entity_id", entity)
        previous = self._emitted.get(key)
        if previous is None:
            event = {"a": {key: dict(s=state["state"], a=state["attributes"], c=state.get("context", {}))}}
        else:
            plus = {}
            if previous["state"] != state["state"]:
                plus["s"] = state["state"]
            changed = {k: v for k, v in state["attributes"].items() if previous["attributes"].get(k) != v}
            if changed:
                plus["a"] = changed
            old_context, context = previous.get("context", {}), state.get("context", {})
            if old_context != context:
                # HA's common shape is just a new id when the other fields agree.
                rest = {k: v for k, v in context.items() if k != "id"}
                old_rest = {k: v for k, v in old_context.items() if k != "id"}
                plus["c"] = context["id"] if rest == old_rest and context.get("id") else {
                    k: context.get(k) for k in set(context) | set(old_context) if context.get(k) != old_context.get(k)}
            delta = {"+": plus}
            removed = list(previous["attributes"].keys() - state["attributes"].keys())
            if removed:
                delta["-"] = {"a": removed}
            event = {"c": {key: delta}}
        self._emitted[key] = deepcopy(state)
        message = dict(id=sid if subscription is None else subscription, type="event", event=event)
        if self._wire:
            self._wire.push(message)


class _MemoryWire:
    def __init__(self, core):
        self.core, self.closed, self.messages = core, False, []

    def send(self, command):
        self.messages.append(self.core._ws_command(command))
        if self.core._initial is not None:
            self.messages.append(self.core._initial)
            self.core._initial = None

    def receive(self, timeout):
        if self.closed:
            raise AdapterError("device-unreachable")
        return self.messages.pop(0) if self.messages else None

    def push(self, message):
        self.messages.append(deepcopy(message))

    def close(self):
        self.closed = True


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # Test failures must never print protocol payloads or auth headers.
        self.core.violations += 1


class FakeHAServer:
    """Context-managed RFC6455/HTTP server; binds literal loopback only."""
    def __init__(self, core=None, *, socketpairs=False):
        self.core = core or FakeHA()
        self._server = self._thread = self._directory = None
        self._socketpairs, self._peers = socketpairs, []

    def __enter__(self):
        self._directory = tempfile.TemporaryDirectory(prefix="ha-fake-")
        self._authority = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")
        token_file = Path(self._directory.name) / "authority.token"
        fd = os.open(token_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(self._authority)
        self.token_file = token_file
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _reply(self, status, value=None, retry=None):
                raw = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                if retry is not None:
                    self.send_header("Retry-After", str(retry))
                self.end_headers()
                self.wfile.write(raw)
                self.close_connection = True

            def _http(self, method):
                try:
                    if not hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + outer._authority):
                        self._reply(401)
                        return
                    raw = None
                    if method == "POST":
                        size = int(self.headers.get("Content-Length", "0"))
                        if not 0 < size <= MAX_RESPONSE_BYTES:
                            self._reply(413)
                            return
                        raw = json.loads(self.rfile.read(size))
                    reply = outer.core.http(method, self.path, raw, 3)
                    self._reply(reply.status, reply.value, reply.retry_after)
                except Exception:
                    self._reply(503)

            def do_POST(self):
                self._http("POST")

            def do_GET(self):
                if self.path != "/api/websocket":
                    self._http("GET")
                    return
                if self.headers.get("Upgrade", "").lower() != "websocket":
                    self._reply(400)
                    return
                key = self.headers.get("Sec-WebSocket-Key", "")
                accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
                self.send_response(101, "Switching Protocols")
                self.send_header("Upgrade", "websocket")
                self.send_header("Connection", "Upgrade")
                self.send_header("Sec-WebSocket-Accept", accept)
                self.end_headers()
                wire = _ServerWire(self.connection, self.rfile)
                try:
                    wire.push(dict(type="auth_required", ha_version="2026.1.0"))
                    auth = wire.read()
                    outer.core.auth_attempts += 1
                    valid = (isinstance(auth, dict) and set(auth) == {"type", "access_token"}
                             and auth["type"] == "auth" and isinstance(auth["access_token"], str)
                             and hmac.compare_digest(auth["access_token"], outer._authority)
                             and not outer.core.unauthorized)
                    del auth
                    wire.push(dict(type="auth_ok" if valid else "auth_invalid"))
                    if not valid:
                        return
                    outer.core._wire = wire
                    while True:
                        command = wire.read()
                        wire.push(outer.core._ws_command(command))
                        if outer.core._initial is not None:
                            wire.push(outer.core._initial)
                            outer.core._initial = None
                except (OSError, EOFError, ValueError):
                    pass
                finally:
                    wire.close()
                    self.close_connection = True

        self._handler = Handler
        if self._socketpairs:
            self.endpoint = "http://127.0.0.1:8123"
            return self
        try:
            self._server = _Server(("127.0.0.1", 0), Handler)
        except OSError:
            self._directory.cleanup()
            raise
        self._server.core = self.core
        self.endpoint = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs=dict(poll_interval=.01), daemon=True)
        self._thread.start()
        return self

    def transport(self):
        return HAHTTPTransport(endpoint=self.endpoint, token_file=self.token_file,
                               socket_factory=self.connect if self._socketpairs else None)

    def connect(self, address, timeout=None, source_address=None, **kwargs):
        """Test-only socketpair connector: never opens a network destination."""
        if not self._socketpairs or address != ("127.0.0.1", 8123):
            raise ValueError("unexpected fake destination")
        client, server = socket.socketpair()
        client.settimeout(timeout)
        def handle():
            try:
                self._handler(server, ("127.0.0.1", 0), None)
            except (OSError, ValueError):
                pass
            finally:
                # Keep the peer alive until the client closes its completed
                # exchange. On macOS an already disconnected AF_UNIX socket
                # rejects SO_LINGER changes; real TCP peers are covered too.
                try:
                    server.settimeout(3)
                    server.recv(1)
                except OSError:
                    pass
                server.close()
        thread = threading.Thread(target=handle, daemon=True)
        self._peers.append((server, thread))
        thread.start()
        return _SocketPair(client)

    def __exit__(self, *args):
        if self.core._wire:
            self.core._wire.close()
        if self._server:
            self._server.shutdown()
            self._server.server_close()
        if self._thread:
            self._thread.join(timeout=3)
        for server, thread in self._peers:
            try:
                server.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            thread.join(timeout=3)
        if self._directory:
            self._directory.cleanup()


class _ServerWire:
    def __init__(self, connection, reader):
        self._connection, self._reader = connection, reader
        self._lock = threading.Lock()
        connection.settimeout(3)

    def _exact(self, size):
        raw = self._reader.read(size)
        if len(raw) != size:
            raise EOFError()
        return raw

    def read(self):
        head = self._exact(2)
        if head[0] != 0x81 or not head[1] & 128:
            raise ValueError()
        size = head[1] & 127
        if size in (126, 127):
            size = int.from_bytes(self._exact(2 if size == 126 else 8), "big")
        if size > MAX_RESPONSE_BYTES:
            raise ValueError()
        mask, raw = self._exact(4), self._exact(size)
        return json.loads(bytes(v ^ mask[i % 4] for i, v in enumerate(raw)))

    def push(self, value):
        raw = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()
        size = len(raw)
        head = bytes((0x81, size if size < 126 else 126 if size < 65536 else 127))
        if size >= 126:
            head += struct.pack("!H" if size < 65536 else "!Q", size)
        with self._lock:
            self._connection.sendall(head + raw)

    def close(self):
        try:
            self._connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


class _SocketPair:
    """AF_UNIX peer with the one TCP socket option http.client expects."""
    def __init__(self, sock):
        self._sock = sock

    def __getattr__(self, name):
        return getattr(self._sock, name)

    def setsockopt(self, level, option, value):
        if (level, option) != (socket.IPPROTO_TCP, socket.TCP_NODELAY):
            self._sock.setsockopt(level, option, value)
