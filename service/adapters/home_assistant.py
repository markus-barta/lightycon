"""Private, explicitly bound HA transport and v3 adapter.

Construction is inert. Commands use only REST light services; WebSocket is an
optional filtered observation channel. No raw reply, endpoint, binding or token
belongs in a projection, exception, log or capture. The controller still owns
inventory/physical-output review, arbitration, the shared curve and scheduling.
"""

from __future__ import annotations

import base64
import colorsys
from datetime import datetime
from email.utils import parsedate_to_datetime
from collections import deque
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from functools import wraps
from inspect import Parameter, signature
import logging
import hashlib
import http.client
import json
import math
import os
import re
import selectors
import socket
import ssl
import stat
import struct
import threading
import time
import uuid
from typing import Protocol
from types import SimpleNamespace
from urllib.parse import urlsplit
from .ha_recovery import HARecoveryJournal, HADeviceEvidence
from .ha_profiles import HARecoveryProfile

from .base import (
    AdapterConfig, AdapterError, AdapterSnapshot, ColourFrame, DispatchContext, DispatchRecord, DispatchResult,
    QuarantineState, ReconciliationSnapshot, EffectCurrent, EffectRef, Effects, HAClient,
    EffectsCache, Layout, Moment, PairingReply, PlaySettings, RouteObservation,
    Support, capabilities, connection_truth, fresh, fresh_at_request, public_times, require_fits, revision,
    MAX_RESPONSE_BYTES, MAX_RAW_BYTES, MAX_FRAME_SAMPLES, GUARD_VALID_SECONDS, REQUEST_SECONDS,
)


def _clock():
    return Moment(time.time(), time.monotonic())


def _number(value, low, high):
    return type(value) in (int, float) and low <= value <= high and math.isfinite(value)


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def _json(raw):
    def pairs(items):
        value = {}
        for key, item in items:
            if key in value:
                raise ValueError()
            value[key] = item
        return value
    try:
        if len(raw) > MAX_RAW_BYTES:
            raise AdapterError("size-limit")
        value = json.loads(raw, object_pairs_hook=pairs,
                           parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        # Also rejects lone surrogates, including those escaped in JSON.
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return value
    except AdapterError:
        raise
    except Exception:
        raise AdapterError("device-unreachable") from None


def _changed_states(value, bound):
    if not isinstance(value, list):
        raise HARequestError("ambiguous-command", "uncertain")
    if len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")) > MAX_RAW_BYTES:
        raise HARequestError("ambiguous-command", "uncertain")
    result = []
    for raw in value:
        if (not isinstance(raw, dict) or not isinstance(raw.get("entity_id"), str)
                or len(raw["entity_id"]) > 255
                or not re.fullmatch(r"[a-z_]+\.[a-z0-9_]+", raw["entity_id"])
                or not isinstance(raw.get("state"), str) or len(raw["state"]) > 255
                or not isinstance(raw.get("attributes"), dict)):
            raise HARequestError("ambiguous-command", "uncertain")
        if raw["entity_id"] in bound:
            _state(raw, raw["entity_id"])
            result.append(raw)
    return result


@dataclass(frozen=True, repr=False)
class HABinding:
    """Private reviewed configuration, never enrollment input.

    reviewed attests explicit physical ownership/membership review, including
    aliases/aggregates. protected is an extra deny list; registry ownership
    validation must also include every underlying direct and HA destination.
    guard_verified attests sensor membership, ordering and freshness semantics.
    """
    entities: tuple[str, ...] = ()
    reviewed: bool = False
    guard: str | None = None
    guard_verified: bool = False
    protected: tuple[str, ...] = ()
    # Exact versioned integration recovery profile; missing/unknown is unbound.
    profile: HARecoveryProfile | None = None

    def __post_init__(self):
        if (type(self.entities) is not tuple or len(self.entities) > 4
                or any(not isinstance(e, str) or not re.fullmatch(r"light\.[a-z0-9_]{1,128}", e)
                       for e in self.entities)
                or len(set(self.entities)) != len(self.entities)
                or type(self.reviewed) is not bool or type(self.guard_verified) is not bool
                or self.guard is not None and (not isinstance(self.guard, str)
                    or not re.fullmatch(r"binary_sensor\.[a-z0-9_]{1,128}", self.guard))
                or type(self.protected) is not tuple
                or any(not isinstance(e, str) for e in self.protected)):
            raise AdapterError("bad-request")

    @property
    def bound(self):
        from .ha_profiles import eligible_profile
        return bool(self.reviewed and self.entities and not set(self.entities).intersection(self.protected)
                    and eligible_profile(self.profile))

    @property
    def observed_entities(self):
        return self.entities + ((self.guard,) if self.guard and self.guard_verified else ())


@dataclass(frozen=True, repr=False)
class HTTPReply:
    status: int
    value: object = None
    retry_after: float | None = None
    closed_verified: bool = False
    completed_mono: float | None = None
    # Private HA-clock anchor; never projected to the reader.
    ha_date: float | None = None


@dataclass(frozen=True, repr=False)
class _ReadReply:
    value: object
    ha_date: float | None
    reported: object = None
    restored: bool = False


class HARequestError(AdapterError):
    """Value-free transport outcome. Never retain the underlying exception."""
    def __init__(self, word, outcome):
        super().__init__(word)
        self.outcome = outcome


class _Exchange:
    """One bounded background drain; only minimized outcomes escape the worker."""
    def __init__(self):
        self.done = threading.Event()
        self.transmitted = False
        self.reply = self.failure = None
        self.closed_verified = False
        self.completed_mono = None
        self.connection = self.response = self.sock = self.socket_hold = None
        self.cancelled = threading.Event()
        self.worker_ident = None
        self.abort_fallback = False
        self.socket_descriptor = -1
        self.linger_verified = False
        self._close_lock = threading.Lock()
        self._handoff = threading.Lock()

    def wait_for_caller(self, timeout):
        return self.done.wait(timeout)

    def abort(self):
        with self._close_lock:
            self.cancelled.set()
            sock = self.sock
            if sock:
                try:
                    # Preserve the fd until the reader leaves recv/poll. RD
                    # wakes even a subsequent recv without sending a clean FIN.
                    if isinstance(sock, ssl.SSLSocket):
                        socket.socket.shutdown(sock, socket.SHUT_RD)
                    else:
                        sock.shutdown(socket.SHUT_RD)
                except OSError:
                    pass
        if self.worker_ident != threading.get_ident():
            # Never wait under a mutex the request thread needs for finally.
            if self.done.wait(1):
                return
            self.abort_fallback = True
        self._close()

    def _close(self, *, graceful=False):
        with self._close_lock:
            sock = self.sock
            # SHUT_RD can turn a pending read into EOF. A later successful
            # parse must never override an abort already requested here.
            abortive = self.cancelled.is_set() or not graceful
            try:
                if sock is not None and not abortive:
                    # Serialize normal completion with abort. Only a fully
                    # consumed exchange turns off its crash-abort policy.
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 0, 0))
            finally:
                if self.response:
                    self.response.close()
                if self.connection:
                    self.connection.close()
                if self.socket_hold:
                    self.socket_hold.close()
                if sock:
                    sock.close()
            # Object identity is authoritative even after numeric fd reuse.
            self.closed_verified = bool(sock is not None and self.socket_descriptor >= 0
                and self.linger_verified and sock.fileno() == -1)


class _AbortableSSLSocket(ssl.SSLSocket):
    """Keep abort wakeups outside OpenSSL so EOF cannot send a TLS alert."""

    def _io(self, operation, *args):
        exchange = getattr(self, "_exchange", None)
        if exchange is None:  # TLS handshake precedes the exchange handoff.
            return operation(*args)
        timeout = self.gettimeout()
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            with exchange._close_lock:
                if exchange.cancelled.is_set():
                    raise OSError("request-cancelled")
                # Only a nonblocking SSL call may hold the abort mutex. The
                # raw SHUT_RD cannot race an SSL read into generating an alert.
                self.setblocking(False)
                try:
                    return operation(*args)
                except ssl.SSLWantReadError:
                    reading = True
                    if timeout == 0:
                        raise
                except ssl.SSLWantWriteError:
                    reading = False
                    if timeout == 0:
                        raise
                finally:
                    self.settimeout(timeout)
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                raise TimeoutError("request-timeout")
            # SHUT_RD wakes read readiness immediately. A backpressured write
            # also checks cancellation within the abort's one-second bound.
            wait = remaining if reading else min(0.1, remaining if remaining is not None else 0.1)
            with selectors.DefaultSelector() as selector:
                selector.register(self, selectors.EVENT_READ if reading else selectors.EVENT_WRITE)
                ready = selector.select(wait)
            if not ready and (reading or remaining is not None and wait >= remaining):
                raise TimeoutError("request-timeout")
            # Recheck cancellation under the mutex before reentering OpenSSL.

    def read(self, length=1024, buffer=None):
        return self._io(super().read, length, buffer)

    def send(self, data, flags=0):
        return self._io(super().send, data, flags)


class HAIO(Protocol):
    """Injected private I/O. Implementations suppress all protocol logging.

    http must enforce timeout, bound replies, never follow redirects, and never
    put auth/header/path/reply contents into errors. websocket authenticates
    internally from the configured token file; it never returns the token.
    """
    def http(self, method, path, body, timeout) -> HTTPReply: ...
    def websocket(self, timeout): ...


class _Idle(Exception):
    pass


class _WebSocket:
    """Bounded RFC6455 text transport, no compression or protocol debug logs."""

    def __init__(self, sock):
        self._sock = sock

    def _read(self, size, deadline, *, idle=False):
        chunks = bytearray()
        while len(chunks) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AdapterError("deadline-exceeded")
            self._sock.settimeout(remaining)
            try:
                block = self._sock.recv(size - len(chunks))
            except TimeoutError:
                if idle and not chunks:
                    raise _Idle() from None
                raise AdapterError("device-unreachable") from None
            if not block:
                raise AdapterError("device-unreachable")
            chunks.extend(block)
        return bytes(chunks)

    def _send(self, opcode, raw):
        if len(raw) > MAX_RESPONSE_BYTES:
            raise AdapterError("size-limit")
        mask = os.urandom(4)
        n = len(raw)
        header = bytes((0x80 | opcode, 0x80 | (n if n < 126 else 126 if n < 65536 else 127)))
        if n >= 126:
            header += struct.pack("!H" if n < 65536 else "!Q", n)
        self._sock.sendall(header + mask + bytes(c ^ mask[i % 4] for i, c in enumerate(raw)))

    def send(self, value):
        try:
            self._send(1, json.dumps(value, separators=(",", ":"), ensure_ascii=False,
                                     allow_nan=False).encode("utf-8"))
        except AdapterError:
            raise
        except Exception:
            raise AdapterError("device-unreachable") from None

    def receive(self, timeout):
        deadline = time.monotonic() + timeout
        payload = bytearray()
        started = False
        try:
            for _ in range(64):  # also bounds control/fragment storms
                head = self._read(2, deadline, idle=not started)
                final, opcode, masked, n = bool(head[0] & 128), head[0] & 15, head[1] & 128, head[1] & 127
                if head[0] & 112 or masked:
                    raise AdapterError("device-unreachable")
                if n >= 126:
                    n = struct.unpack("!H" if n == 126 else "!Q", self._read(2 if n == 126 else 8, deadline))[0]
                if n > MAX_RAW_BYTES or len(payload) + n > MAX_RAW_BYTES:
                    raise AdapterError("size-limit")
                if opcode >= 8 and (not final or n > 125):
                    raise AdapterError("device-unreachable")
                raw = self._read(n, deadline)
                if opcode == 8:
                    raise AdapterError("device-unreachable")
                if opcode in (9, 10):
                    if opcode == 9:
                        self._send(10, raw)
                    continue
                if opcode not in (0, 1) or opcode == 0 and not started or opcode == 1 and started:
                    raise AdapterError("device-unreachable")
                started = True
                payload.extend(raw)
                if final:
                    return _json(bytes(payload).decode("utf-8"))
            raise AdapterError("device-unreachable")
        except _Idle:
            return None  # quiet is not stream loss; no observations are renewed
        except AdapterError:
            raise
        except Exception:
            raise AdapterError("device-unreachable") from None

    def close(self):
        try:
            self._sock.close()
        except OSError:
            pass


class HAHTTPTransport:
    """Standard-library transport. Only this object reads credential bytes.

    Use a reviewed HTTPS origin outside loopback. Paths and credentials are
    configured privately; redirects/proxies/userinfo/query strings are refused.
    Real token files are never read by agent workers; tests use synthetic files.
    """

    def __init__(self, *, token_file, endpoint="http://127.0.0.1:8123", socket_factory=None):
        try:
            parsed = urlsplit(endpoint)
            if (parsed.scheme not in ("http", "https") or not parsed.hostname
                    or parsed.username is not None or parsed.password is not None
                    or parsed.query or parsed.fragment or parsed.path not in ("", "/")
                    or parsed.scheme == "http" and parsed.hostname not in ("127.0.0.1", "::1", "localhost")):
                raise ValueError()
            self._host, self._port = parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)
            self._tls, self._token_file = parsed.scheme == "https", os.fspath(token_file)
            self._socket_factory = socket_factory
        except Exception:
            raise AdapterError("bad-request") from None

    def _token(self):
        try:
            fd = os.open(self._token_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)
                        or info.st_nlink != 1 or not 1 <= info.st_size <= 16384):
                    raise ValueError()
                raw = stream.read(16385)
            token = raw.decode("ascii").rstrip("\r\n")
            if not token or len(raw) > 16384 or any(ord(c) <= 32 or ord(c) >= 127 for c in token):
                raise ValueError()
            return token
        except Exception:
            pass
        raise AdapterError("needs-secret")

    def http(self, method, path, body, timeout):
        if method == "POST":
            return self._write(path, body, timeout)
        exchange = _Exchange()
        exchange.worker_ident = threading.get_ident()
        timer = None
        failure = None
        complete = False
        try:
            token = self._token()
            connection = (http.client.HTTPSConnection if self._tls else http.client.HTTPConnection)(
                self._host, self._port, timeout=timeout)
            exchange.connection = connection
            connection.set_debuglevel(0)
            connection._create_connection = self._open_abortive_socket
            if self._tls:
                connection._context.sslsocket_class = _AbortableSSLSocket
            timer = threading.Timer(timeout, exchange.abort)
            timer.daemon = True
            timer.start()
            connection.connect()
            exchange.sock = connection.sock
            if self._tls:
                exchange.sock._exchange = exchange
            exchange.socket_descriptor = exchange.sock.fileno()
            exchange.linger_verified = exchange.sock.getsockopt(socket.SOL_SOCKET, socket.SO_LINGER, 8) == struct.pack("ii", 1, 0)
            if not exchange.linger_verified or exchange.cancelled.is_set():
                raise AdapterError("deadline-exceeded")
            exchange.socket_hold = exchange.sock.makefile("rb")
            headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
            raw = None if body is None else json.dumps(body, separators=(",", ":"), allow_nan=False).encode()
            connection.request(method, path, body=raw, headers=headers)
            reply = connection.getresponse()
            exchange.response = reply
            retry = reply.getheader("Retry-After")
            retry = float(retry) if retry and re.fullmatch(r"\d+(?:\.\d+)?", retry) else None
            data = reply.read(MAX_RAW_BYTES + 1)
            if len(data) > MAX_RAW_BYTES or not reply.isclosed():
                raise AdapterError("size-limit")
            try:
                date = parsedate_to_datetime(reply.getheader("Date")).timestamp()
            except (TypeError, ValueError, OverflowError):
                date = None
            result = HTTPReply(reply.status, _json(data) if reply.status == 200 else None, retry, ha_date=date)
            complete = True
            return result
        except AdapterError as exc:
            failure = exc.word
        except Exception:
            failure = "device-unreachable"
        finally:
            if timer:
                timer.cancel()
            try:
                exchange._close(graceful=True) if complete else exchange.abort()
            except Exception:
                exchange.closed_verified = False
            exchange.done.set()
        raise HARequestError(failure, "not-sent")

    def _write(self, path, body, timeout):
        # Token and JSON validation precede thread creation/transmission. No
        # underlying exception, headers or authentication material is retained.
        token = self._token()
        raw = json.dumps(body, separators=(",", ":"), allow_nan=False).encode()
        exchange = _Exchange()
        def run():
            exchange.worker_ident = threading.get_ident()
            timer = None
            try:
                connection = (http.client.HTTPSConnection if self._tls else http.client.HTTPConnection)(
                    self._host, self._port, timeout=timeout + 60)
                exchange.connection = connection
                connection.set_debuglevel(0)
                if self._tls:
                    connection._context.sslsocket_class = _AbortableSSLSocket
                connection._create_connection = self._open_abortive_socket
                connection.connect()
                exchange.sock = connection.sock
                if self._tls:
                    exchange.sock._exchange = exchange
                # Keep an owning reference until final close, even when
                # HTTPResponse consumes a Connection: close response and
                # releases its own file before we can turn linger off.
                exchange.socket_hold = exchange.sock.makefile("rb")
                exchange.socket_descriptor = exchange.sock.fileno()
                exchange.linger_verified = exchange.sock.getsockopt(
                    socket.SOL_SOCKET, socket.SO_LINGER, 8) == struct.pack("ii", 1, 0)
                if not exchange.linger_verified:
                    raise HARequestError("device-unreachable", "not-sent")
                # The handoff lock excludes a connect finishing after the caller
                # has classified the request as not sent.
                with exchange._handoff:
                    if exchange.cancelled.is_set():
                        raise HARequestError("deadline-exceeded", "not-sent")
                    exchange.transmitted = True
                connection.request("POST", path, body=raw, headers={
                    "Authorization": "Bearer " + token, "Content-Type": "application/json"})
                response = connection.getresponse()
                exchange.response = response
                data = response.read(MAX_RAW_BYTES + 1)
                if len(data) > MAX_RAW_BYTES or not response.isclosed():
                    raise AdapterError("size-limit")
                retry = response.getheader("Retry-After")
                retry = float(retry) if retry and re.fullmatch(r"\d+(?:\.\d+)?", retry) else None
                exchange.reply = HTTPReply(response.status, _json(data) if response.status == 200 else None, retry)
            except Exception as exc:
                exchange.failure = HARequestError("ambiguous-command" if exchange.transmitted else (
                    exc.word if isinstance(exc, AdapterError) else "device-unreachable"),
                    "uncertain" if exchange.transmitted else "not-sent")
            finally:
                try:
                    if exchange.reply is not None:
                        exchange._close(graceful=True)
                    else:
                        exchange.abort()
                except Exception:
                    exchange.closed_verified = False
                exchange.completed_mono = time.monotonic()
                exchange.done.set()
        # The total timer includes connect/header/body reads and the full D=60.
        timer = threading.Timer(max(0, timeout) + 60, exchange.abort)
        timer.daemon = True
        timer.start()
        worker = threading.Thread(target=run, daemon=True, name="ha-write-drain")
        worker.start()
        if exchange.wait_for_caller(max(0, timeout)):
            timer.cancel()
            if exchange.failure:
                exchange.failure.exchange = exchange
                raise exchange.failure from None
            return replace(exchange.reply, closed_verified=exchange.closed_verified,
                           completed_mono=exchange.completed_mono)
        with exchange._handoff:
            if not exchange.transmitted:
                exchange.cancelled.set()
        error = HARequestError("ambiguous-command" if exchange.transmitted else "deadline-exceeded",
                               "uncertain" if exchange.transmitted else "not-sent")
        error.exchange = exchange
        raise error

    def _open_abortive_socket(self, address, timeout, source_address=None):
        # Configure linger on a newly opened socket BEFORE connect/HTTP/TLS.
        # The injected factory is used only by isolated socketpair peers.
        if self._socket_factory:
            sock = self._socket_factory(address, timeout=timeout)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                if sock.getsockopt(socket.SOL_SOCKET, socket.SO_LINGER, 8) != struct.pack("ii", 1, 0):
                    raise OSError()
                return sock
            except Exception:
                sock.close()
                raise
        for family, kind, protocol, _, target in socket.getaddrinfo(*address, 0, socket.SOCK_STREAM):
            sock = socket.socket(family, kind, protocol)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                if sock.getsockopt(socket.SOL_SOCKET, socket.SO_LINGER, 8) != struct.pack("ii", 1, 0):
                    raise OSError()
                sock.settimeout(timeout)
                if source_address:
                    sock.bind(source_address)
                sock.connect(target)
                return sock
            except Exception:
                sock.close()
        raise OSError()

    def websocket(self, timeout):
        wire = None
        try:
            token = self._token()
            deadline = time.monotonic() + timeout
            sock = socket.create_connection((self._host, self._port), timeout=timeout)
            wire = _WebSocket(sock)
            if self._tls:
                wire._sock = ssl.create_default_context().wrap_socket(sock, server_hostname=self._host)
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            host = f"[{self._host}]" if ":" in self._host else self._host
            request = (f"GET /api/websocket HTTP/1.1\r\nHost: {host}:{self._port}\r\n"
                       f"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                       "Sec-WebSocket-Version: 13\r\n\r\n")
            wire._sock.sendall(request.encode("ascii"))
            header = bytearray()
            while not header.endswith(b"\r\n\r\n") and len(header) < 8192:
                header.extend(wire._read(1, deadline))
            lines = header.decode("ascii").split("\r\n")
            fields = {line.split(":", 1)[0].lower(): line.split(":", 1)[1].strip()
                      for line in lines[1:] if ":" in line}
            expected = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
            if (lines[0] != "HTTP/1.1 101 Switching Protocols" or fields.get("upgrade", "").lower() != "websocket"
                    or fields.get("connection", "").lower() != "upgrade"
                    or fields.get("sec-websocket-accept") != expected):
                raise AdapterError("device-unreachable")
            def receive():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AdapterError("deadline-exceeded")
                return wire.receive(remaining)
            if receive().get("type") != "auth_required":
                raise AdapterError("device-unreachable")
            wire.send({"type": "auth", "access_token": token})
            reply = receive()
            if reply.get("type") == "auth_invalid":
                raise AdapterError("needs-secret")
            if reply.get("type") != "auth_ok":
                raise AdapterError("device-unreachable")
            return wire
        except AdapterError:
            if wire:
                wire.close()
            raise
        except Exception:
            if wire:
                wire.close()
            raise AdapterError("device-unreachable") from None


class HABudget:
    """Share ONE instance across HA clients and their underlying controllers.

    No burst, no retry queue. Underlying spacing is supplied from reviewed
    controller policy. wait is injected for deterministic tests; it must advance
    the monotonic clock. Admission rechecks deadline/generation after waiting.
    """

    def __init__(self, *, clock=_clock, wait=time.sleep):
        self.clock, self.wait = clock, wait
        self._lock = threading.Lock()
        self._next_global = 0
        self._lights, self._entities, self._controllers = {}, {}, {}
        self._drain = None

    def perform(self, operation, *, light, controller, spacing, entity=None, poll_interval=5,
                write=False, deadline, is_current):
        remaining = deadline - self.clock().mono
        if remaining <= 0 or not self._lock.acquire(timeout=remaining):
            raise AdapterError("deadline-exceeded")
        try:
            if self._drain is not None:
                if not self._drain.done.is_set():
                    raise AdapterError("deadline-exceeded")
                self._drain = None
            now = self.clock().mono
            due = max(now, self._next_global, self._controllers.get(controller, 0),
                      self._lights.get(light, 0) if write else 0,
                      self._entities.get((controller, entity), 0) if entity else 0)
            if not is_current():
                raise AdapterError("deadline-exceeded")
            if due >= deadline:
                raise AdapterError("deadline-exceeded")
            if due > now:
                self.wait(due - now)
            now = self.clock().mono
            if now < due or now >= deadline or not is_current():
                raise AdapterError("deadline-exceeded")
            self._next_global = now + .5
            self._controllers[controller] = now + spacing
            if write:
                self._lights[light] = now + 1
            if entity:
                self._entities[(controller, entity)] = now + poll_interval
            try:
                return operation(deadline - now)
            except HARequestError as exc:
                if getattr(exc, "exchange", None) is not None:
                    self._drain = exc.exchange
                raise
        finally:
            self._lock.release()


_SHARED_BUDGET = HABudget()  # lock/state only; importing performs no I/O


class HomeAssistantClient:
    """Closed HA client. All I/O is behind the allowlist and shared budget."""

    def __init__(self, binding: HABinding, io: HAIO, *, light="reference", clock=_clock,
                 budget=None, controller="reference", controller_spacing=.5,
                 verify_observation=None, dedicated_user=None, recovery_store=None,
                 observe_recovery=None):
        if (not isinstance(binding, HABinding) or not _number(controller_spacing, .5, 60)
                or not isinstance(light, str) or re.fullmatch(r"[a-z0-9-]{1,24}", light) is None):
            raise AdapterError("bad-request")
        self.binding, self._io, self._clock = binding, io, clock
        self._budget = budget if budget is not None else _SHARED_BUDGET
        self._light, self._controller, self._spacing = light, controller, controller_spacing
        self.authorized = False
        self._states = {}
        self._wire = self._subscription = None
        self._continuous_since = None
        self._recovery_anchor = None
        self._hue_recovery = None
        self._last_receive_idle = False
        self._recovery_event_drain = None
        self._next_id, self._next_connect, self._failures = 1, 0, 0
        self._filtered_supported = True
        self._blocked_until, self._http_failures = 0, 0
        self._epoch = 0
        self._closed = False
        self._service_fields = {}
        self._echoes = deque(maxlen=16384)
        self._pending = 0
        self._event_states = {}
        self._state_lock = threading.RLock()
        self._verify_observation = verify_observation
        self.dedicated_user = dedicated_user
        self._bound_user = dedicated_user
        self._history = deque(maxlen=4096)
        self._buffered = {}  # latest observation per configured entity; at most five
        self._request_active = False
        self.binding_signature = revision([binding.entities,
            asdict(binding.profile) if binding.bound else None, dedicated_user])
        self.recovery = HARecoveryJournal(recovery_store, self.binding_signature,
            window_for=binding.profile.window_for if binding.bound else None)
        if not self.recovery.failed and self.recovery.value["pending"] and not self.recovery.value["quarantined"]:
            # A crash can happen after the durable pre-send marker and before
            # the caller had a chance to create an uncertainty epoch.
            try:
                self.recovery.quarantine()
            except AdapterError:
                pass
        self._observe_recovery = observe_recovery
        self._drains = {}
        self._drain_epochs = {}
        self.late_outcomes = deque(maxlen=128)
        # Single-instance assumption: all sockets of the dead process closed
        # before this start. Never reuse persisted monotonic timestamps.
        started = self._clock().mono
        self._closed_dispatches = {key: started for key in self.recovery.value["pending"]}
        self._intent = {}
        self._monitor_until = self._clock().mono + 600 if self.recovery.value["cleared"] else 0
        self.clearance_mode = None
        self._completed_clearance = None
        restored = tuple(self.recovery.value["pending"])
        self._identifiers = {key: i for i, key in enumerate(restored, 1)}
        self._dispatch_ordinal = len(restored)
        self.dispatches = deque((DispatchRecord(i, self.recovery.value["epoch"], "uncertain")
            for i in self._identifiers.values()), maxlen=128)
        self._request_local = threading.local()
        self._last_suspicion_mono = started if self.recovery.value["backoff"]["k"] or self.recovery.value["backoff"]["active"] else None
        self._suspicion_origin = started
        if self._last_suspicion_mono is not None:
            try:
                self.recovery.change(lambda value: value["backoff"].update(last_suspicion_wall=self._clock().wall))
            except AdapterError:
                pass

    @property
    def stream_healthy(self):
        return self._wire is not None

    @property
    def recovery_capable(self):
        return not self.recovery.failed and self._binding_reviewed

    @property
    def _binding_reviewed(self):
        """Binding eligibility independent of the recovery journal's health."""
        user = self.dedicated_user
        return (user == self._bound_user and isinstance(user, str)
                and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", user) is not None
                and self.binding.bound
                and (callable(self._hue_recovery) if self.binding.profile.observation_rule == "direct-hue" else
                     callable(self._observe_recovery) or self.binding.profile.observation_rule in ("reported", "continuous-events")))

    def validate_selection(self):
        """Pure pre-commit route gate; failure changes no route or lease."""
        if not self.binding.bound or not self.recovery_capable:
            raise AdapterError("ha-unbound")

    def validate_call(self, method, path, body):
        if not self.binding.bound or not self.recovery_capable:
            raise AdapterError("ha-unbound")
        if method == "GET" and body is None and path in (
                "/api/", "/api/services", *("/api/states/" + e for e in self.binding.observed_entities)):
            return False, path[12:] if path.startswith("/api/states/") else None
        if method != "POST" or path not in ("/api/services/light/turn_on", "/api/services/light/turn_off"):
            raise AdapterError("unsupported")
        if not isinstance(body, dict):
            raise AdapterError("bad-request")
        entities = body.get("entity_id")
        if (not isinstance(entities, list) or not entities or any(not isinstance(e, str) for e in entities)
                or len(set(entities)) != len(entities) or any(e not in self.binding.entities for e in entities)):
            raise AdapterError("bad-request")
        colours = {"hs_color", "rgb_color", "color_temp_kelvin", "effect"}
        allowed = {"entity_id", "transition"}
        if path.endswith("turn_on"):
            allowed |= colours | {"brightness_pct"}
        if body.keys() - allowed or len(body.keys() & colours) > 1:
            raise AdapterError("bad-request")
        if "brightness_pct" in body and not _number(body["brightness_pct"], 0, 100):
            raise AdapterError("bad-request")
        if "transition" in body and not _number(body["transition"], 0, 3600):
            raise AdapterError("bad-request")
        for key, limits in (("hs_color", (359.999999, 100)), ("rgb_color", (255, 255, 255))):
            if key in body and (not isinstance(body[key], list) or len(body[key]) != len(limits)
                    or any(not _number(v, 0, m) or key == "rgb_color" and type(v) is not int
                           for v, m in zip(body[key], limits))):
                raise AdapterError("bad-request")
        if "color_temp_kelvin" in body and not _integer(body["color_temp_kelvin"], 2000, 6536):
            raise AdapterError("bad-request")
        if "effect" in body:
            if not isinstance(body["effect"], str):
                raise AdapterError("bad-request")
            EffectRef("ha:" + revision(["ha", body["effect"]]), body["effect"])
        require_fits(body)
        service = path.rsplit("/", 1)[-1]
        if service not in self._service_fields or body.keys() - {"entity_id"} - set(self._service_fields[service]):
            raise AdapterError("unsupported")
        for entity in entities:
            cached = self._states.get(entity)
            if not cached or not fresh(cached[1].mono, self._clock().mono, 30) or cached[0]["state"] not in ("on", "off"):
                raise AdapterError("device-unreachable")
            attrs = cached[0]["attributes"]
            modes, features = _entity_support(attrs)
            if ("hs_color" in body and not modes.intersection({"hs", "xy", "rgb", "rgbw", "rgbww"})
                    or "rgb_color" in body and not modes.intersection({"hs", "rgb", "rgbw", "rgbww", "xy"})
                    or "color_temp_kelvin" in body and "color_temp" not in modes
                    or "brightness_pct" in body and not modes - {"onoff"}
                    or "transition" in body and not features & 32):
                raise AdapterError("unsupported")
            if "effect" in body:
                effects = attrs.get("effect_list")
                if not features & 4 or not isinstance(effects, list):
                    raise AdapterError("unsupported")
                if body["effect"] not in effects:
                    raise AdapterError("bad-request")
            if "color_temp_kelvin" in body:
                low, high = _kelvin_bounds(attrs)
                if not low <= body["color_temp_kelvin"] <= high:
                    raise AdapterError("unsupported")
        return True, None

    def request(self, method, path, body=None, *, deadline=None, is_current=lambda: True):
        if method != "POST":
            reply = self._request(method, path, body, deadline=deadline, is_current=is_current)
            return reply.value if isinstance(reply, _ReadReply) else reply
        self._request_local.identifier = None
        try:
            result = self._request(method, path, body, deadline=deadline, is_current=is_current)
        except AdapterError as exc:
            outcome = getattr(exc, "outcome", "not-sent")
            epoch = None
            if outcome == "uncertain":
                try:
                    epoch = self.recovery.quarantine()
                except AdapterError:
                    epoch = max(1, self.recovery.value["epoch"] + 1)
            result = DispatchResult(outcome, cancelled=outcome == "uncertain",
                quarantine_epoch=epoch, error=exc.word)
        identifier = self._request_local.identifier
        with self._state_lock:
            if identifier is not None:
                self._dispatch_ordinal += 1
                self._identifiers[identifier] = self._dispatch_ordinal
                self.dispatches.append(DispatchRecord(self._dispatch_ordinal,
                    result.quarantine_epoch or self.recovery.value["epoch"], result.outcome,
                    draining=identifier in self._drains))
                if identifier in self._drains:
                    self._drain_epochs[identifier] = result.quarantine_epoch
                # Bound settled private identifier accounting too.
                retained = {r.ordinal for r in self.dispatches}
                self._identifiers = {key: ordinal for key, ordinal in self._identifiers.items()
                                     if ordinal in retained or key in self._drains}
        return result

    def _request(self, method, path, body=None, *, deadline=None, is_current=lambda: True):
        if self._closed:
            raise AdapterError("device-unreachable")
        write, entity = self.validate_call(method, path, body)
        deadline = self._clock().mono + REQUEST_SECONDS if deadline is None else deadline
        if self._clock().mono < self._blocked_until:
            raise AdapterError("device-unreachable")
        epoch = self._epoch
        binding = self.binding
        current = lambda: self._epoch == epoch and self.binding is binding and is_current()
        attempted = False
        identifier = None
        def operation(timeout):
            nonlocal attempted, identifier
            self.validate_call(method, path, body)
            if write:
                identifier = uuid.uuid4().hex
                self._request_local.identifier = identifier
                try:
                    self.recovery.mark(identifier, path.rsplit("/", 1)[-1], body)
                except AdapterError:
                    raise HARequestError("device-unreachable", "not-sent") from None
            attempted = True
            self._request_active = True
            if write:
                with self._state_lock:
                    self._pending += 1
                    self._history.append((self._clock().mono, path.rsplit("/", 1)[-1], deepcopy(body)))
            try:
                reply = self._io.http(method, path, deepcopy(body), timeout)
                if write and reply.closed_verified and _number(reply.completed_mono, 0, math.inf):
                    self._closed_dispatches[identifier] = reply.completed_mono
                if write and reply.status == 200 and isinstance(reply.value, list):
                    # HA REST collects only states carrying THIS service-call
                    # context (APIDomainServicesView). No equality/time heuristic.
                    with self._state_lock:
                        for raw in _changed_states(reply.value, self.binding.entities):
                            context = _context(raw.get("context"))
                            if context.get("id"):
                                self._echoes.append((raw["entity_id"], context["id"]))
                return reply
            finally:
                self._request_active = False
                if write:
                    with self._state_lock:
                        self._pending -= 1
        failure = None
        outcome = "not-sent"
        try:
            reply = self._budget.perform(operation, light=self._light, controller=self._controller,
                spacing=self._spacing, entity=entity,
                poll_interval=5,
                write=write, deadline=deadline, is_current=current)
        except AdapterError as exc:
            if identifier and getattr(exc, "exchange", None) is not None:
                self._drains[identifier] = exc.exchange
            outcome = getattr(exc, "outcome", "definitely-rejected" if exc.word == "needs-secret"
                              else "uncertain" if write and attempted else "not-sent")
            failure = "ambiguous-command" if outcome == "uncertain" else exc.word
        except Exception:
            outcome = "uncertain" if write and attempted else "not-sent"
            failure = "ambiguous-command" if outcome == "uncertain" else "device-unreachable"
        if failure:
            if failure == "needs-secret":
                self._revoke()
            if write:
                if identifier and outcome != "uncertain":
                    self._retire(identifier)
            raise HARequestError(failure, outcome)
        if reply.status in (401, 403):
            self._revoke()
            if identifier:
                self._retire(identifier)
            raise HARequestError("needs-secret", "definitely-rejected")
        if reply.status == 429:
            self._http_failures += 1
            retry = reply.retry_after
            self._blocked_until = self._clock().mono + (retry if _number(retry, 0, 60)
                else (1, 2, 4, 8, 16, 30)[min(self._http_failures - 1, 5)])
            if identifier:
                self._retire(identifier)
            raise HARequestError("device-unreachable", "definitely-rejected")
        if reply.status != 200:
            uncertain = write and reply.status not in (400, 404, 422)
            outcome = "uncertain" if uncertain else "definitely-rejected"
            if identifier and not uncertain:
                self._retire(identifier)
            raise HARequestError("ambiguous-command" if uncertain else "device-unreachable", outcome)
        self.authorized = True
        self._http_failures = 0
        if write:
            if not isinstance(reply.value, list):
                raise HARequestError("ambiguous-command", "uncertain")
            cancelled = not current() or self._clock().mono >= deadline
            if identifier:
                self._retire(identifier)
            cancelled = cancelled or self.recovery.failed
            if not cancelled:
                for e in body["entity_id"]:
                    self._intent[e] = (path.rsplit("/", 1)[-1], deepcopy(body))
            return DispatchResult("accepted", cancelled=cancelled,
                error="deadline-exceeded" if cancelled else None)
        if self._clock().mono >= deadline or not current():
            raise HARequestError("deadline-exceeded", "not-sent")
        if entity:
            state = _state(reply.value, entity)
            self._states[entity] = (state, self._clock())
            return _ReadReply(deepcopy(state), reply.ha_date, reply.value.get("last_reported"),
                              "restored" in reply.value["attributes"])
        if path == "/api/services":
            self._service_fields = _services(reply.value)
            return _ReadReply(deepcopy(self._service_fields), reply.ha_date)
        return _ReadReply({"ok": True}, reply.ha_date)

    def _retire(self, identifier):
        try:
            self.recovery.retire(identifier)
            self._closed_dispatches.pop(identifier, None)
        except AdapterError:
            # Endpoint acceptance is unchanged by a failed retirement. Startup
            # and subsequent work fail closed on the durable pending marker.
            pass

    def drain_replies(self):
        for identifier, exchange in tuple(self._drains.items()):
            if not exchange.done.is_set():
                continue
            outcome = "uncertain"
            reply = exchange.reply
            if isinstance(reply, HTTPReply):
                try:
                    if reply.status == 200 and isinstance(reply.value, list):
                        _changed_states(reply.value, self.binding.entities)
                        outcome = "accepted"
                    elif reply.status in (400, 401, 403, 404, 422, 429):
                        outcome = "definitely-rejected"
                except Exception:
                    pass
            epoch = self._drain_epochs.pop(identifier, None)
            self.late_outcomes.append((identifier, outcome, epoch))
            ordinal = self._identifiers.get(identifier)
            with self._state_lock:
                self.dispatches = deque((replace(r, outcome=outcome, draining=False, late_reply=True)
                    if r.ordinal == ordinal else r for r in self.dispatches), maxlen=128)
            if exchange.closed_verified and identifier in self.recovery.value["pending"]:
                self._closed_dispatches[identifier] = exchange.completed_mono
            # A late reply reclassifies; it cannot retire quarantine or prove
            # that an integration's deferred/retried downstream work completed.
            del self._drains[identifier]

    def _device_evidence(self, epoch, after, deadline, current):
        if not self.recovery_capable or not current():
            return None
        try:
            if self.binding.profile.observation_rule == "direct-hue":
                # Only the approved direct Hue read-only provider may supply
                # this evidence. HA caches/events and generic observers cannot.
                observer = self._hue_recovery
            else:
                observer = self._observe_recovery if callable(self._observe_recovery) else self._profile_observation
            if not callable(observer):
                return None
            result = observer(epoch=epoch, binding=self.binding_signature,
                profile=self.binding.profile, after=after, deadline=deadline, is_current=current)
            if (not isinstance(result, HADeviceEvidence) or type(result.epoch) is not int
                    or result.epoch != epoch or result.binding != self.binding_signature
                    or result.profile_version != self.binding.profile.version
                    or result.origin != "device" or result.optimistic is not False
                    or result.restored is not False or result.cached is not False
                    or not isinstance(result.started, Moment) or not isinstance(result.finished, Moment)
                    or not after <= result.started.mono <= result.finished.mono <= self._clock().mono < deadline
                    or set(result.states) != set(self.binding.entities) or not current()):
                return None
            states = {}
            for entity, raw in result.states.items():
                state = _state(raw, entity)
                attrs = state["attributes"]
                modes, features = _entity_support(attrs)
                if (state["state"] not in ("on", "off") or not modes or attrs.get("assumed_state") is True
                        or "restored" in raw["attributes"]):
                    return None
                if modes - {"onoff"} and not _integer(attrs.get("brightness"), 0, 255):
                    return None
                if features & 4 and "effect" not in attrs:
                    return None
                if attrs.get("effect") is not None and not isinstance(attrs["effect"], str):
                    return None
                mode = attrs.get("color_mode")
                if mode not in modes:
                    return None
                colour_modes = modes - {"onoff", "brightness", "white"}
                if colour_modes:
                    if mode not in colour_modes:
                        return None
                    value = attrs.get({"hs": "hs_color", "xy": "xy_color", "rgb": "rgb_color",
                                       "rgbw": "rgbw_color", "rgbww": "rgbww_color",
                                       "color_temp": "color_temp_kelvin"}.get(mode, ""))
                    if mode == "color_temp":
                        if not _integer(value, 1, 100000):
                            return None
                    else:
                        limits = {"hs": (360, 100), "xy": (1, 1), "rgb": (255, 255, 255),
                                  "rgbw": (255,) * 4, "rgbww": (255,) * 5}.get(mode)
                        if (not limits or not isinstance(value, (list, tuple)) or len(value) != len(limits)
                                or any(not _number(v, 0, maximum) for v, maximum in zip(value, limits))):
                            return None
                states[entity] = (state, result.finished)
            return states
        except Exception:
            return None

    def _profile_observation(self, *, epoch, binding, profile, after, deadline, is_current):
        """A7 availability assumptions, not physical attribution or ordering.

        The anchor GET and every evidence GET use the closed request table and
        shared budget. Never compare HA wall time with local monotonic time.
        Scheduler ticks advance this state machine; no foreground delay waits.
        """
        continuity = self._continuous_since if profile.observation_rule == "continuous-events" else None
        if profile.observation_rule == "continuous-events" and continuity is None:
            return None
        key = (epoch, binding, profile.version, after, continuity)
        if self._recovery_anchor is None or self._recovery_anchor[0] != key:
            reply = self._request("GET", "/api/", deadline=deadline, is_current=is_current)
            anchor = reply.ha_date
            if not _number(anchor, 0, math.inf) or not is_current():
                return None
            self._recovery_anchor = (key, anchor, self._clock().mono)
            return None
        _, anchor, received = self._recovery_anchor
        if self._clock().mono < received + 1 + profile.fetch_seconds:
            return None
        started, states = self._clock(), {}
        for entity in self.binding.entities:
            reply = self._request("GET", "/api/states/" + entity, deadline=deadline, is_current=is_current)
            raw, reported, restored = reply.value, reply.reported, reply.restored
            # last_updated is not an observation-start timestamp and is never
            # a fallback. Even unchanged device reports have last_reported.
            try:
                report_time = datetime.fromisoformat(reported.replace("Z", "+00:00"))
                if report_time.tzinfo is None:
                    return None
                stamp = report_time.timestamp()
            except (AttributeError, TypeError, ValueError, OverflowError):
                return None
            if (restored or raw["state"] not in ("on", "off")
                    or not _number(reply.ha_date, anchor + 1 + profile.fetch_seconds, math.inf)
                    or stamp > reply.ha_date + 1):
                return None
            if profile.observation_rule == "reported" and stamp < anchor + 1 + profile.fetch_seconds:
                return None
            # For quiet push devices, fresh last_reported is deliberately not
            # required: the named event-maintained-state assumption applies.
            states[entity] = dict(entity_id=entity, **raw)
        if callable(self._recovery_event_drain):
            self._recovery_event_drain()
        if (not is_current() or profile.observation_rule == "continuous-events"
                and (self._continuous_since != continuity or not self.stream_healthy)):
            return None
        return HADeviceEvidence(epoch, binding, profile.version, started, self._clock(), states)

    def _reset_backoff(self):
        if self._last_suspicion_mono is not None and self._clock().mono - self._last_suspicion_mono >= 86400:
            self.recovery.change(lambda value: value["backoff"].update(k=0))
            self._last_suspicion_mono = None

    def relaxed_observation(self, epoch, *, deadline, is_current):
        self.drain_replies()
        self._reset_backoff()
        value = self.recovery.value
        pending, backoff = value["pending"], value["backoff"]
        if (self.recovery.failed or epoch != value["epoch"] or not is_current()
                or not (pending or backoff["active"]) or set(pending) - self._closed_dispatches.keys()):
            return None
        try:
            transitions = [command["body"].get("transition", 0) for command in pending.values()]
            if any(not _number(t, 0, 3600) for t in transitions):
                return None
            normal = max(self.binding.profile.window_for(max(transitions, default=0)),
                         backoff["normal_window"] if backoff["active"] else 0)
            window = self.binding.profile.backed_off_window(normal, backoff["k"]) if backoff["active"] else normal
        except (TypeError, ValueError):
            return None
        after = self._suspicion_origin + window if backoff["active"] else 0
        if pending:
            after = max(after, max(self._closed_dispatches[key] for key in pending) + window)
        if self.binding.profile.observation_rule == "continuous-events" and not callable(self._observe_recovery):
            if self._continuous_since is None:
                self.disconnect()
                self.subscribe(deadline=deadline)
            if self._continuous_since is None:
                return None
            after = max(after, self._continuous_since + window)
        if self._clock().mono < after:
            return None
        return self._device_evidence(epoch, after, deadline, is_current)

    def record_clearance(self, epoch, states, *, mode):
        if self.recovery.failed or epoch != self.recovery.value["epoch"]:
            raise AdapterError("device-unreachable")
        baseline = {e: s[0] for e, s in states.items()}
        def update(value):
            if value["epoch"] != epoch:
                raise AdapterError("deadline-exceeded")
            # A suspicion recovery retains only the commands not already used
            # by a suspicion. No pending dispatch is needed for this epoch.
            commands = list(value["pending"].values())
            if value["backoff"]["active"] and value["cleared"]:
                commands = (commands + value["cleared"]["commands"])[:128]
            value["cleared"] = dict(mode=mode, epoch=epoch, profile=self.binding.profile.version,
                commands=commands, baseline=deepcopy(baseline), diagnostic_until_wall=self._clock().wall + 600)
            value["pending"] = {}
            value["quarantined"] = False
            value["backoff"]["active"] = False
        self.recovery.change(update)
        if self.recovery.value["epoch"] != epoch or self.recovery.value["quarantined"]:
            raise AdapterError("deadline-exceeded")
        self._completed_clearance = (epoch, deepcopy(states), mode)
        # Qualifying actual evidence also refreshes the private dispatch
        # validation cache, so a new Start after a long S can proceed.
        self._states.update(deepcopy(states))
        self._closed_dispatches.clear()
        self.clearance_mode = mode
        self._monitor_until = self._clock().mono + 600
        self._intent = {e: ("observed", deepcopy(state)) for e, state in baseline.items()}
        if mode == "cleared by relaxation":
            with self._state_lock:
                self.dispatches = deque((replace(r, cleared_by_relaxation=True)
                    if r.epoch == epoch else r for r in self.dispatches), maxlen=128)

    @staticmethod
    def _control(state):
        attrs = state.get("attributes", {})
        keys = ("brightness", "effect", "color_mode", "hs_color", "xy_color", "rgb_color",
                "rgbw_color", "rgbww_color", "color_temp_kelvin")
        return state.get("state"), {k: attrs[k] for k in keys if k in attrs}

    def suspected_late_write(self, *, deadline, is_current):
        self._reset_backoff()
        record = self.recovery.value["cleared"]
        if not record or record["mode"] != "cleared by relaxation" or self._clock().mono > self._monitor_until:
            return False
        epoch = self.recovery.value["epoch"]
        after = self._recovery_anchor[0][3] if self._recovery_anchor else self._clock().mono
        states = self._device_evidence(epoch, after, deadline, is_current)
        if states is None or not is_current() or self.recovery.value["epoch"] != epoch:
            return False
        baseline = {e: s[0] for e, s in states.items()}
        matched = []
        for index, command in enumerate(record["commands"]):
            for entity in command["body"]["entity_id"]:
                state = baseline[entity]
                previous = record["baseline"].get(entity)
                intent = self._intent.get(entity)
                matches_intent = intent is not None and (self._control(state) == self._control(intent[1])
                    if intent[0] == "observed" else self._matches(intent[0], intent[1], state))
                if (previous is not None and self._control(previous) != self._control(state)
                        and self._matches(command["service"], command["body"], state) and not matches_intent):
                    matched.append(index)
                    break
        if not matched:
            if any(self._control(record["baseline"].get(e, {})) != self._control(state)
                   for e, state in baseline.items()):
                def remember(value):
                    if value["epoch"] != epoch or not is_current():
                        raise AdapterError("deadline-exceeded")
                    value["cleared"]["baseline"] = deepcopy(baseline)
                self.recovery.change(remember)
            return False
        now = self._clock()
        def update(value):
            if value["epoch"] != epoch or not is_current():
                raise AdapterError("deadline-exceeded")
            normal = max(self.binding.profile.window_for(record["commands"][i]["body"].get("transition", 0))
                         for i in matched)
            normal = max(normal, value["backoff"]["normal_window"] if value["backoff"]["active"] else 0)
            k = min(value["backoff"]["k"] + 1, 2**63 - 1)
            value["epoch"] += 1
            value["quarantined"] = True
            value["backoff"].update(k=k, last_suspicion_wall=now.wall, normal_window=normal, active=True)
            value["cleared"]["baseline"] = deepcopy(baseline)
            value["cleared"]["commands"] = [c for i, c in enumerate(record["commands"]) if i not in matched]
            entry = dict(code="suspected-late-write", light=self._light, k=k, epoch=value["epoch"], at=now.wall)
            value["incidents"] = (value["incidents"] + [entry])[-32:]
        self.recovery.change(update)
        self._last_suspicion_mono = self._suspicion_origin = now.mono
        self._intent = {e: ("observed", deepcopy(state)) for e, state in baseline.items()}
        self._recovery_anchor = None
        logging.getLogger(__name__).warning("suspected-late-write light=%s k=%d epoch=%d",
            self._light, self.recovery.value["backoff"]["k"], self.recovery.value["epoch"])
        return True

    def states(self, *, deadline, is_current=lambda: True):
        result = {}
        for entity in self.binding.entities:
            cached = self._states.get(entity)
            if cached is None or not fresh(cached[1].mono, self._clock().mono, 4.999999):
                self.request("GET", "/api/states/" + entity, deadline=deadline, is_current=is_current)
            result[entity] = deepcopy(self._states[entity])
        return result

    def is_echo(self, entity, state):
        context = state.get("context", {})
        with self._state_lock:
            return bool(context.get("id") and (entity, context["id"]) in self._echoes
                        and self.classify(entity, state) == "echo")

    def classify(self, entity, state):
        """Private association is distinct from exact REST context attribution.

        Power is exact. Colour/brightness mismatch has no production foreign
        meaning until conversion/gamut/transition tolerances are reviewed.
        All plausible commands, rather than only the newest, participate.
        """
        if entity not in self.binding.entities:
            return "unclassified"
        now = self._clock().mono
        plausible = [(service, body) for at, service, body in self._history
                     if entity in body["entity_id"]
                     and 0 <= now - at <= self.binding.profile.report_seconds + 5 + body.get("transition", 0)]
        if plausible and state.get("state") in ("on", "off"):
            if all(state["state"] != ("on" if service == "turn_on" else "off")
                   for service, _ in plausible):
                return "foreign"
        context = state.get("context") or {}
        exact = bool(context.get("id") and (entity, context["id"]) in self._echoes)
        if exact and any(self._matches(service, body, state) for service, body in plausible):
            return "echo"
        return "unclassified"

    @staticmethod
    def _matches(service, body, state):
        if state.get("state") != ("on" if service == "turn_on" else "off"):
            return False
        attrs = state.get("attributes", {})
        return all(attrs.get(key) == value for key, value in body.items()
                   if key not in ("entity_id", "transition", "brightness_pct")) and (
            "brightness_pct" not in body or attrs.get("brightness") == round(body["brightness_pct"] * 255 / 100))

    def reconciliation(self, epoch, *, deadline, is_current):
        """Private integration evidence gate, disabled without a reviewed verifier.

        The verifier must prove device provenance AND completion/ordering after
        every potentially effective old write for this epoch. HA context,
        assumed_state absence, timestamps and GET success cannot do that.
        It returns the epoch it verified; older callbacks cannot clear a new one.
        """
        if self._verify_observation is None:
            return None
        observations = {}
        for entity in self.binding.entities:
            self.request("GET", "/api/states/" + entity, deadline=deadline, is_current=is_current)
            observations[entity] = deepcopy(self._states[entity])
        if not is_current() or any(s[0]["state"] not in ("on", "off") for s in observations.values()):
            return None
        # A detached snapshot: the verifier cannot mutate the committed cache.
        try:
            proof = self._verify_observation(epoch, deepcopy(observations))
        except Exception:
            return None  # failed private evidence never clears an epoch or leaks
        if type(proof) is int and proof == epoch and is_current():
            return observations
        return None

    def subscribe(self, *, deadline=None):
        if self._closed:
            return False
        if not self.binding.bound or not self.recovery_capable:
            raise AdapterError("ha-unbound")
        if self._wire is not None:
            return True
        if not self._filtered_supported or self._clock().mono < self._next_connect:
            return False
        deadline = self._clock().mono + REQUEST_SECONDS if deadline is None else deadline
        wire = None
        epoch = self._epoch
        try:
            remaining = deadline - self._clock().mono
            if remaining <= 0:
                raise AdapterError("deadline-exceeded")
            wire = self._io.websocket(remaining)
            self.authorized = True
            sid = self._next_id
            self._next_id += 1
            wire.send(dict(id=sid, type="subscribe_entities",
                           entity_ids=list(self.binding.observed_entities)))
            reply = wire.receive(max(.001, deadline - self._clock().mono))
            if (not isinstance(reply, dict) or reply.get("type") != "result" or reply.get("id") != sid
                    or type(reply.get("success")) is not bool):
                raise AdapterError("device-unreachable")
            if not reply["success"]:
                self._filtered_supported = False
                wire.close()
                return False  # REST only; never broaden a rejected subscription
            # The positive result acknowledges the precise filter we sent. HA
            # has no filter echo; any incompatible echo is refused defensively.
            echoed = reply.get("result")
            if isinstance(echoed, dict) and echoed.get("entity_ids", list(self.binding.observed_entities)) != list(
                    self.binding.observed_entities):
                raise AdapterError("device-unreachable")
            if self._clock().mono >= deadline or self._closed or self._epoch != epoch:
                raise AdapterError("deadline-exceeded")
            self._wire, self._subscription = wire, sid
            # HA sends the initial filtered snapshot immediately after result.
            # Consume it before declaring the stream healthy or allowing it to
            # masquerade as a foreign change after a subsequent command.
            initial = self.poll_events(timeout=max(.001, deadline - self._clock().mono))
            if (self._wire is None or set(initial) != set(self.binding.observed_entities)
                    or self._clock().mono >= deadline):
                raise AdapterError("device-unreachable")
            self._failures = 0
            self._continuous_since = (self._clock().mono if all(
                initial[e][0]["state"] in ("on", "off") for e in self.binding.entities) else None)
            return True
        except Exception as exc:
            if wire:
                wire.close()
            self.disconnect()
            if isinstance(exc, AdapterError) and exc.word == "needs-secret":
                self._revoke()
            self._failures += 1
            self._next_connect = self._clock().mono + (1, 2, 4, 8, 16, 30)[min(self._failures - 1, 5)]
            return False

    def poll_events(self, *, timeout=1):
        """One scheduler-driven receive; callers fence callbacks by generation.

        Returns minimized private states keyed by configured ID, with actual
        observation moments. Unrelated subscription/entity/membership is dropped.
        A stream loss invalidates guard observations immediately.
        """
        self._last_receive_idle = False
        if self._wire is None:
            return {}
        with self._state_lock:
            if not self._pending and self._buffered:
                changes = dict(self._buffered)
                self._buffered.clear()
                return changes
        try:
            message = self._wire.receive(timeout)
            self._last_receive_idle = message is None
            if (not isinstance(message, dict) or message.get("type") != "event"
                    or message.get("id") != self._subscription):
                return {}
            event = message.get("event")
            if not isinstance(event, dict):
                return {}
            changes = {}
            # subscribe_entities uses compressed additions, changes and removals.
            # Keep its own baseline: REST snapshots must not corrupt a WS diff.
            for entity in self.binding.observed_entities:
                added = event.get("a", {}).get(entity)
                delta = event.get("c", {}).get(entity)
                removed = entity in event.get("r", [])
                if added is not None:
                    if not isinstance(added, dict):
                        raise AdapterError("device-unreachable")
                    raw = dict(entity_id=entity, state=added.get("s"), attributes=added.get("a"),
                               context=_context(added.get("c")))
                elif delta is not None:
                    if not isinstance(delta, dict) or entity not in self._event_states:
                        raise AdapterError("device-unreachable")
                    raw = deepcopy(self._event_states[entity])
                    plus, minus = delta.get("+", {}), delta.get("-", {})
                    if "s" in plus:
                        raw["state"] = plus["s"]
                    if "a" in plus:
                        raw["attributes"].update(plus["a"])
                    for key in minus.get("a", []):
                        raw["attributes"].pop(key, None)
                    if "c" in plus:
                        context = plus["c"]
                        if isinstance(context, str):
                            raw["context"] = dict(raw.get("context", {}), id=context)
                        elif isinstance(context, dict):
                            raw["context"] = _context(dict(raw.get("context", {}), **context))
                        elif context is None:
                            raw["context"] = {}
                        else:
                            raise AdapterError("device-unreachable")
                elif removed:
                    raw = dict(entity_id=entity, state="unavailable", attributes={})
                else:
                    continue
                state = _state(raw, entity)
                if entity in self.binding.entities and state["state"] not in ("on", "off"):
                    self._continuous_since = None
                    self._recovery_anchor = None
                self._event_states[entity] = dict(entity_id=entity, **deepcopy(state))
                observation = (state, self._clock())
                self._states[entity] = observation
                changes[entity] = deepcopy(observation)
            with self._state_lock:
                if self._pending:
                    for entity, observation in tuple(changes.items()):
                        if (observation[0]["state"] in ("off", "unknown", "unavailable")
                                or entity == self.binding.guard and observation[0]["state"] != "off"):
                            self._buffered.pop(entity, None)
                            continue  # safety signals never wait for correlation
                        self._buffered[entity] = observation
                        del changes[entity]
            return changes
        except Exception:
            self.disconnect()
            self._failures += 1
            self._next_connect = self._clock().mono + (1, 2, 4, 8, 16, 30)[min(self._failures - 1, 5)]
            return {}

    def disconnect(self):
        self._continuous_since = None
        self._recovery_anchor = None
        if self._wire:
            self._wire.close()
        self._wire = self._subscription = None
        self._event_states.clear()
        self._buffered.clear()
        if self.binding.guard:
            self._states.pop(self.binding.guard, None)

    def _revoke(self):
        self.authorized = False
        self._states.clear()
        self.disconnect()

    def ping(self, *, timeout=1):
        if self._wire is None:
            return False
        try:
            sid = self._next_id
            self._next_id += 1
            self._wire.send(dict(id=sid, type="ping"))
            # Do not consume/drop ordered events waiting for a pong. The
            # scheduler receives the pong via poll_events like other messages.
            return True
        except Exception:
            self.disconnect()
            return False

    def close(self):
        self._epoch += 1
        self._closed = True
        if self._wire and self._subscription:
            try:
                sid = self._next_id
                self._next_id += 1
                self._wire.send(dict(id=sid, type="unsubscribe_events", subscription=self._subscription))
            except Exception:
                pass
        self.disconnect()


def _context(raw):
    if isinstance(raw, str):
        raw = {"id": raw}
    if not isinstance(raw, dict):
        return {}
    return {key: value for key in ("id", "parent_id", "user_id") if key in raw
            and ((value := raw[key]) is None or isinstance(value, str) and 1 <= len(value) <= 128
                 and re.fullmatch(r"[a-zA-Z0-9_-]+", value))}


def _state(raw, entity):
    if not isinstance(raw, dict) or raw.get("entity_id") != entity:
        raise AdapterError("device-unreachable")
    attrs = raw.get("attributes")
    if not isinstance(attrs, dict) or raw.get("state") not in ("on", "off", "unknown", "unavailable"):
        raise AdapterError("device-unreachable")
    fields = ("supported_color_modes", "supported_features", "min_color_temp_kelvin",
              "max_color_temp_kelvin", "effect_list", "effect", "brightness", "color_mode",
              "hs_color", "rgb_color", "rgbw_color", "rgbww_color", "xy_color", "color_temp_kelvin", "assumed_state")
    # Context/user ids remain private correlation data, never public projection.
    return dict(state=raw["state"], attributes={k: deepcopy(attrs[k]) for k in fields if k in attrs},
                context=_context(raw.get("context")))


def _services(raw):
    if not isinstance(raw, list):
        raise AdapterError("device-unreachable")
    domains = [item for item in raw if isinstance(item, dict) and item.get("domain") == "light"]
    if len(domains) != 1 or not isinstance(domains[0].get("services"), dict):
        return {}
    result = {}
    for service in ("turn_on", "turn_off"):
        detail = domains[0]["services"].get(service)
        if isinstance(detail, dict) and isinstance(detail.get("fields"), dict):
            fields = set(detail["fields"])
            # HA retains collapsed sections in /api/services. Flatten only field
            # sections, never selector/filter metadata or arbitrary dictionaries.
            for section in detail["fields"].values():
                if isinstance(section, dict) and isinstance(section.get("fields"), dict):
                    fields.update(section["fields"])
            result[service] = sorted(fields & {
                "brightness_pct", "transition", "hs_color", "rgb_color", "color_temp_kelvin", "effect"})
    return result


def _entity_support(attrs):
    modes, features = attrs.get("supported_color_modes"), attrs.get("supported_features", 0)
    allowed = {"onoff", "brightness", "color_temp", "hs", "rgb", "rgbw", "rgbww", "xy", "white"}
    if (not isinstance(modes, list) or not modes or len(modes) > len(allowed)
            or any(not isinstance(m, str) or m not in allowed for m in modes)
            or len(set(modes)) != len(modes) or not _integer(features, 0, 65535)):
        return frozenset(), 0
    return frozenset(modes), features


def _kelvin_bounds(attrs):
    low, high = attrs.get("min_color_temp_kelvin"), attrs.get("max_color_temp_kelvin")
    if not _integer(low, 1, 100000) or not _integer(high, low, 100000):
        raise AdapterError("unsupported")
    return max(2000, low), min(6536, high)


def _valid_colour(colour):
    return (isinstance(colour, dict) and (colour.keys() == {"ct"} and _integer(colour["ct"], 153, 500)
        or colour.keys() == {"hue", "sat"} and _number(colour["hue"], 0, 359.999999)
        and _number(colour["sat"], 0, 100) and round(colour["hue"], 1) == colour["hue"]
        and round(colour["sat"], 4) == colour["sat"]))


def _settings(settings):
    if (not isinstance(settings, PlaySettings) or not isinstance(settings.program, str)
            or not re.fullmatch(r"[a-z0-9-]{1,24}", settings.program)
            or not _integer(settings.brightness, 1, 100) or not _integer(settings.round, 2, 3600)
            or not _integer(settings.offset, 0, 359) or not _integer(settings.transition, 0, 100)
            or settings.plays not in ("loop", "pingpong") or settings.direction not in ("forward", "reverse")):
        raise AdapterError("bad-request")


def _rgb(colour, *, channels_only=False):
    """Inherited xy-srgb-d65-v1 CT approximation; no alternate scene evaluator."""
    if "hue" in colour:
        channels = colorsys.hsv_to_rgb(colour["hue"] / 360, colour["sat"] / 100, 1)
    else:
        t = 1000000 / colour["ct"]
        x = (-.2661239e9 / t**3 - .2343580e6 / t**2 + .8776956e3 / t + .179910 if t <= 4000
             else -3.0258469e9 / t**3 + 2.1070379e6 / t**2 + .2226347e3 / t + .240390)
        y = (-1.1063814*x**3 - 1.34811020*x*x + 2.18555832*x - .20219683 if t <= 2222
             else -.9549476*x**3 - 1.37418593*x*x + 2.09137015*x - .16748867 if t <= 4000
             else 3.0817580*x**3 - 5.87338670*x*x + 3.75112997*x - .37001483)
        xyz = (x/y, 1, (1-x-y)/y)
        # Numerical inverse of the exact matrix pinned in contract v2 §4.
        inverse = ((3.2404548360214087, -1.5371388501025751, -.498531546868481),
                   (-.9692663898756538, 1.876010928842491, .041556082346673545),
                   (.05564341960421366, -.20402585426769815, 1.0572251624579287))
        linear = [max(0, sum(a*b for a, b in zip(row, xyz))) for row in inverse]
        peak = max(1, *linear)
        channels = [12.92*(c/peak) if c/peak <= .0031308 else 1.055*(c/peak)**(1/2.4)-.055 for c in linear]
    return channels if channels_only else [round(255*c) for c in channels]


def _snapshot(method):
    @wraps(method)
    def run(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return run


def _mutation(*, passive=False):
    def decorate(method):
        @wraps(method)
        def run(self, *args, context=None, **kwargs):
            if self.config.listed_only and not passive:
                return self._result("not-sent", error="listed-only")
            cancelled = method.__name__ == "set_power" and kwargs.get("stop") is True
            if cancelled:
                self._cancel_local()
            previous = getattr(self._operations, "current", None)
            operation = SimpleNamespace(components=[], cancelled=cancelled, context=context, current=self._fence())
            self._operations.current = operation
            try:
                self._check_context(context)
                value = method(self, *args, **kwargs)
                self._check_context(context)
                if isinstance(value, DispatchResult):
                    return value
                return self._result("accepted", cancelled=operation.cancelled,
                    components=tuple(operation.components),
                    frame=deepcopy(value) if isinstance(value, dict) else None,
                    pairing=value if isinstance(value, PairingReply) else None)
            except AdapterError as exc:
                parts = tuple(operation.components)
                outcome = ("uncertain" if "uncertain" in parts else "accepted" if parts and all(
                    c == "accepted" for c in parts) else "known-partial" if "accepted" in parts
                    else "definitely-rejected" if "definitely-rejected" in parts else "not-sent")
                if any(c in ("accepted", "uncertain") for c in parts):
                    self._cancel_local()
                    operation.cancelled = True
                word = exc.word
                if outcome == "uncertain":
                    word = self.truth().connection["blocked"]
                    word = word if word in ("syncing", "sync-unknown") else "ambiguous-command"
                return self._result(outcome, error=word,
                    cancelled=operation.cancelled, components=parts)
            except Exception:
                parts = tuple(operation.components)
                sent = any(c in ("accepted", "uncertain") for c in parts)
                if sent:
                    self._cancel_local()
                outcome = ("uncertain" if "uncertain" in parts else "accepted" if parts and all(
                    c == "accepted" for c in parts) else "known-partial" if "accepted" in parts
                    else "definitely-rejected" if "definitely-rejected" in parts else "not-sent")
                word = "internal"
                if outcome == "uncertain":
                    word = self.truth().connection["blocked"]
                    word = word if word in ("syncing", "sync-unknown") else "ambiguous-command"
                return self._result(outcome, error=word,
                    cancelled=operation.cancelled or sent, components=parts)
            finally:
                self._operations.current = previous
        original = signature(method)
        run.__signature__ = original.replace(parameters=[*original.parameters.values(),
            Parameter("context", Parameter.KEYWORD_ONLY, default=None, annotation=DispatchContext)])
        return run
    return decorate


class HomeAssistantAdapter:
    """One logical light on an explicitly selected HA route.

    selected_fallback is a coordinator decision made BEFORE any command. The
    adapter never selects/fails back/fails over itself. Pass a generation/lease
    fence and on_foreign callback for controller integration. Neither callback
    receives raw HA data. Ambiguous writes require explicit reconciliation.
    """

    def __init__(self, config: AdapterConfig, client: HAClient, *, clock=_clock,
                 selected_fallback=False, direct_paired=False, is_current=lambda: True,
                 on_foreign=lambda: None, hue_guard=None):
        if (config.mode != "home-assistant" and not (config.fallback and selected_fallback)
                or not isinstance(client, HAClient)):
            raise AdapterError("unsupported")
        if config.adapter == "hue":
            client._hue_recovery = getattr(hue_guard, "read_light_state", None)
        if selected_fallback:
            client.validate_selection()
        self.config, self.client, self.clock = config, client, clock
        binding = client.binding
        self._binding = binding
        bound = (binding.bound and client.recovery_capable
                 and (config.adapter != "pendant" or len(binding.entities) == 2))
        self._obs = RouteObservation(selected="home-assistant", direct_paired=direct_paired,
            ha_bound=bound, guard_known=config.adapter != "hue")
        self._parent_current, self._on_foreign = is_current, on_foreign
        self._generation = 0
        self._states, self._services = {}, {}
        self._services_at = None
        self._support = Support(False, False, False, False)
        self._effects, self._frame = None, None
        self._selectors = {}
        self._effects_invalid = False
        self._list_failed = self._current_failed = False
        self._guard = None
        self._lock = threading.RLock()
        self._refreshing, self._command = threading.Lock(), threading.Lock()
        self._quarantine_epoch = 0
        self._seen_states = {}
        self._reconciliation = None
        self._hue_guard = hue_guard
        self._health_due = False
        self._operations = threading.local()
        self._intent_serial = 0
        client._recovery_event_drain = self._drain_recovery_events
        recovery = getattr(client, "recovery", None)
        if recovery is not None and (not recovery.failed or client._binding_reviewed):
            self._quarantine_epoch = max(1, recovery.value["epoch"]) if recovery.failed else recovery.value["epoch"]
            if recovery.failed or recovery.value["pending"] or recovery.value["quarantined"]:
                self._obs = replace(self._obs, ambiguous=True)
                # Startup cannot reuse a previous process's close/timing state.

    @property
    def _request_context(self):
        return getattr(self._operations, "current", None)

    @_snapshot
    def observe(self):
        now = self.clock()
        guard_known, external = self._obs.guard_known, self._obs.external_sync
        if self.config.adapter == "hue":
            guard = self._guard
            guard_known = bool(self._hue_guard and guard
                               and fresh(guard[1].mono, now.mono, GUARD_VALID_SECONDS))
            external = bool(guard_known and guard[0] == "on")
        return replace(self._obs, ha_authorized=self.client.authorized,
                       ha_bound=self._obs.ha_bound and self.client.binding is self._binding and self.client.recovery_capable,
                       ha_usable=self._obs.ha_usable and not self.client.recovery.failed,
                       guard_known=guard_known, external_sync=external)

    @_snapshot
    def truth(self, *, at=None):
        # Use the caller's single captured snapshot time for guard age too.
        now = at or self.clock()
        obs = self.observe()
        if self.config.adapter == "hue":
            known = bool(self._hue_guard and self._guard
                         and fresh_at_request(self._guard[1].mono, now.mono, GUARD_VALID_SECONDS))
            obs = replace(obs, guard_known=known, external_sync=bool(known and self._guard[0] == "on"))
        return connection_truth(self.config, obs, now)

    @_snapshot
    def capabilities(self, *, at=None):
        now = at or self.clock()
        truth = self.truth(at=now)
        supported = self._support if self._obs.ha_bound and self.client.authorized else Support(False, False, False, False)
        return capabilities(self.config, truth, supported, False,
            bool(self._effects and not self._effects_invalid and self._effects.list_valid(now)))

    @_snapshot
    def read_layout(self, *, at=None):
        return Layout("unsupported", reason="home-assistant")

    @_snapshot
    def read_effects(self, *, at=None):
        now = at or self.clock()
        if self._effects_invalid:
            return Effects("unavailable", reason="size-limit")
        if not self._support.effects:
            return Effects("unsupported", reason="not-supported")
        if not self.client.authorized:
            return Effects("unavailable", reason="not-paired")
        result = self._effects.read(now) if self._effects else Effects("unavailable", reason="device-unreachable")
        try:
            require_fits(result.envelope(self.config.light))
        except AdapterError:
            return Effects("unavailable", reason="size-limit")
        return deepcopy(result)

    @_snapshot
    def read_frame(self):
        if self.config.adapter == "pendant":
            raise AdapterError("unsupported")
        return dict(contract_version=3, light=self.config.light, frame=deepcopy(self._frame))

    def _fence(self):
        generation = self._generation
        return lambda: (self._generation == generation and not self._obs.closing
                        and self.client.binding is self._binding and self._parent_current())

    def _cancel_local(self):
        with self._lock:
            self._generation += 1
            self._frame = None
        if getattr(self, "_request_context", None) is not None:
            self._request_context.cancelled = True

    def _result(self, outcome, **kwargs):
        kwargs.setdefault("quarantine_epoch", self._quarantine_epoch if self._obs.ambiguous else None)
        return DispatchResult(outcome, **kwargs)

    def _check_context(self, context):
        if (not isinstance(context, DispatchContext) or not _number(context.deadline, 0, math.inf)
                or self.clock().mono >= context.deadline or context.is_current() is not True):
            raise AdapterError("deadline-exceeded")

    @_snapshot
    def cancel(self):
        if self.config.listed_only:
            return self._result("not-sent", error="listed-only")
        self._cancel_local()
        return self._result("accepted", cancelled=True)

    @_snapshot
    def clear_frame(self):
        if self.config.listed_only:
            return self._result("not-sent", error="listed-only")
        self._frame = None
        return self._result("accepted")

    @property
    def verified_direct(self):
        return False

    @_snapshot
    def connection_refusal(self, *, mode, fallback):
        if self.config.listed_only:
            return "listed-only"
        if mode not in ("direct", "home-assistant") or type(fallback) is not bool:
            return "bad-request"
        if (mode == "home-assistant" or fallback) and not self.observe().ha_bound:
            return "ha-unbound"
        if mode == "direct" and self.config.mode != "direct":
            return "unsupported"  # Direct transport is a different adapter.
        return None

    @_snapshot
    def configure_connection(self, *, mode, fallback):
        refusal = self.connection_refusal(mode=mode, fallback=fallback)
        if refusal:
            return self._result("not-sent", error=refusal)
        self.config = replace(self.config, mode=mode, fallback=fallback)
        return self._result("accepted")

    @_snapshot
    def effect_list_valid(self, *, at):
        return bool(self._effects and not self._effects_invalid and self._effects.list_valid(at))

    @_snapshot
    def snapshot(self):
        with self.client._state_lock:
            records = tuple(self.client.dispatches)
        quarantine = None
        if self._obs.ambiguous:
            quarantine = QuarantineState(self._quarantine_epoch, "home-assistant",
                tuple(f"entity:{i}" for i, _ in enumerate(self._binding.entities)),
                tuple(r.ordinal for r in records if r.epoch <= self._quarantine_epoch), self.client.binding_signature)
        return deepcopy(AdapterSnapshot(self.observe(), self._generation, quarantine, self._reconciliation, records))

    @_mutation()
    def publish_frame(self, frame):
        with self._lock:
            previous = deepcopy(self._frame)
            candidate = deepcopy(frame)
            if not previous or not isinstance(candidate, dict) or set(candidate) != {"sent", "samples"}:
                raise AdapterError("bad-request")
            if not isinstance(candidate["sent"], dict):
                raise AdapterError("bad-request")
            program = candidate["sent"].get("program")
            if not isinstance(program, str) or not re.fullmatch(r"[a-z0-9-]{1,24}", program):
                raise AdapterError("bad-request")
            expected = deepcopy(previous)
            expected["sent"]["program"] = program
            sent = {k: v for k, v in expected["sent"].items() if k != "frame"}
            expected["sent"]["frame"] = revision(dict(sent=sent, samples=expected["samples"]))
            if candidate != expected:
                raise AdapterError("bad-request")
            require_fits(dict(contract_version=3, light=self.config.light, frame=candidate))
            self._check_context(self._request_context.context)
            if not self._request_context.current():
                raise AdapterError("deadline-exceeded")
            self._frame = candidate
            return deepcopy(candidate)

    def update_guard(self, *, external_sync, known=True):
        """Private verified controller ownership signal; never an HA command."""
        if type(external_sync) is not bool or type(known) is not bool:
            raise AdapterError("bad-request")
        with self._lock:
            if external_sync or not known:
                self._cancel_local()
            self._obs = replace(self._obs, external_sync=external_sync, guard_known=known)

    def close(self):
        self._cancel_local()
        self._obs = replace(self._obs, closing=True, ha_usable=False)
        self.client.close()

    def _derive_support(self):
        attrs = [self._states[e][0]["attributes"] for e in self.client.binding.entities if e in self._states]
        complete = len(attrs) == len(self.client.binding.entities) and bool(attrs)
        modes = [_entity_support(a)[0] for a in attrs]
        on_off = complete and all(modes) and {"turn_on", "turn_off"} <= self._services.keys()
        fields = self._services.get("turn_on", frozenset())
        colour = on_off and all(m.intersection({"hs", "rgb", "rgbw", "rgbww", "xy"})
            and bool({"hs_color", "rgb_color"}.intersection(fields)) for m in modes)
        effects = on_off and "effect" in fields and all(_entity_support(a)[1] & 4
            and "effect_list" in a for a in attrs)
        brightness = on_off and "brightness_pct" in fields and all(m - {"onoff"} for m in modes)
        self._support = Support(bool(on_off), bool(colour), bool(effects), False, bool(brightness))

    def _guard_read(self, deadline, current):
        if self.config.adapter != "hue":
            return
        if self._hue_guard is None:
            self._guard = None
            raise AdapterError("sync-unknown")
        start = self.clock().mono
        try:
            # Approved direct Hue adapter read-only interface, never an HA poll.
            # It owns its direct budget/ownership/continuity checks.
            external, observed, ordered = self._hue_guard.read_guard(
                deadline=min(deadline, start + 2), is_current=current)
            if (not current() or type(external) is not bool or ordered is not True
                    or not isinstance(observed, Moment)
                    or not fresh(observed.mono, self.clock().mono, GUARD_VALID_SECONDS)):
                raise AdapterError("sync-unknown")
            self._guard = ("on" if external else "off", observed)
        except Exception:
            self._guard = None
            raise AdapterError("sync-unknown") from None
        if external:
            self._cancel_local()
            raise AdapterError("syncing")

    @_mutation(passive=True)
    def refresh(self, surface):
        if surface not in ("health", "layout", "effect-list", "current"):
            raise AdapterError("bad-request")
        if surface == "layout":
            return
        if not self.observe().ha_bound:
            raise AdapterError("ha-unbound")
        if self._obs.closing:
            raise AdapterError("device-unreachable")
        # A scheduler collision is a skipped observation, never an outage. The
        # transport permit is per request, so commands can run between reads.
        if getattr(self.client, "_request_active", False):
            if surface == "health":
                self._health_due = True
            raise AdapterError("deadline-exceeded")
        if not self._refreshing.acquire(blocking=False):
            raise AdapterError("deadline-exceeded")
        try:
            return self._refresh(surface)
        finally:
            self._refreshing.release()

    def _refresh(self, surface):
        context = self._request_context.context
        deadline = context.deadline
        current = lambda: self._request_context.current() and context.is_current() is True
        self.client.drain_replies()
        self._drain_recovery_events()
        if self._obs.ambiguous:
            return self._reconcile(self._quarantine_epoch, context)
        if self.client.suspected_late_write(deadline=deadline, is_current=current):
            running = self._frame is not None
            self._quarantine(epoch=self.client.recovery.value["epoch"])
            if running:
                self._on_foreign()
            return
        if surface == "health":
            self._obs = replace(self._obs, checked_at=self.clock().wall)
        try:
            if surface == "health":
                self.client.request("GET", "/api/", deadline=deadline, is_current=current)
            if self._services_at is None or not fresh(self._services_at, self.clock().mono, 300):
                self._services = self.client.request("GET", "/api/services", deadline=deadline, is_current=current)
                self._services_at = self.clock().mono
            states = self.client.states(deadline=deadline, is_current=current)
            if not current():
                return
            self._consume_states(states, event=False)
            self._states = states
            self._derive_support()
            usable = self._support.on_off and all(s[0]["state"] in ("on", "off") for s in states.values())
            if surface == "health":
                self._obs = replace(self._obs, ha_health=self.clock().mono if usable else None,
                                    ha_usable=bool(usable), supported=self._support.on_off)
                self._health_due = False
                if self.config.adapter == "hue":
                    self._guard_read(deadline, current)
            if surface == "effect-list":
                self._cache_effects(states, include_list=True)
            elif surface == "current":
                self._cache_effects(states, include_list=False)
            if not usable:
                self._obs = replace(self._obs, ha_health=None, ha_usable=False)
                self._cancel_local()
        except AdapterError as exc:
            if not current():
                raise AdapterError("deadline-exceeded") from None
            if exc.word == "deadline-exceeded":
                raise  # local permit/budget/fence refusal changes no freshness
            if exc.word not in ("syncing", "sync-unknown") and (surface == "health" or exc.word == "needs-secret"):
                self._obs = replace(self._obs, ha_health=None, ha_usable=False)
                self._cancel_local()
            if self._effects:
                if surface == "effect-list":
                    self._list_failed = True
                elif surface == "current":
                    self._current_failed = True
                self._effects = replace(self._effects, failed=True)
            raise

    @_mutation(passive=True)
    def reconcile(self, *, epoch):
        if type(epoch) is not int or epoch != self._quarantine_epoch or not self._obs.ambiguous:
            raise AdapterError("deadline-exceeded")
        return self._reconcile(epoch, self._request_context.context)

    def _reconcile(self, epoch, context):
        deadline = context.deadline
        current = lambda: (self._quarantine_epoch == epoch and self._obs.ambiguous
            and self.client.binding is self._binding and context.is_current() is True
            and self.clock().mono < deadline and not self._obs.closing)
        completed = self.client._completed_clearance
        committed = bool(completed and completed[0] == epoch and self.client.recovery.value["epoch"] == epoch
                         and not self.client.recovery.value["quarantined"])
        if committed:
            _, states, mode = completed
        else:
            if self.client.suspected_late_write(deadline=deadline, is_current=current):
                self._quarantine(epoch=self.client.recovery.value["epoch"])
                return
            states = self.client.reconciliation(epoch, deadline=deadline, is_current=current)
            mode = "proof"
            if states is None:
                states = self.client.relaxed_observation(epoch, deadline=deadline, is_current=current)
                mode = "cleared by relaxation"
            continuous = self.client._continuous_since
            self._drain_recovery_events()
            if (self.client.binding.profile.observation_rule == "continuous-events"
                    and not callable(self.client._observe_recovery)
                    and (continuous is None or continuous != self.client._continuous_since)):
                states = None
        if states is None:
            return
        if self.config.adapter == "hue":
            self._guard_read(deadline, current)
        if not current():
            raise AdapterError("deadline-exceeded")
        if not committed:
            # Journal durability may wait on disk. Never hold a snapshot lock
            # across it. A completed journal change can be adopted next tick
            # if this caller's deadline expires during persistence.
            self.client.record_clearance(epoch, states, mode=mode)
        with self._lock:
            if (not current() or self.client.recovery.value["epoch"] != epoch
                    or self.client.recovery.value["quarantined"]):
                raise AdapterError("deadline-exceeded")
            observed = max((state[1] for state in states.values()), key=lambda at: at.mono)
            normalized = {f"entity:{i}": dict(state=states[e][0]["state"],
                attributes=deepcopy(self.client._control(states[e][0])[1]))
                for i, e in enumerate(self.client.binding.entities)}
            self._reconciliation = ReconciliationSnapshot(epoch, observed,
                max((r.ordinal for r in self.client.dispatches), default=0), normalized,
                mode == "proof", True, True, True, mode == "cleared by relaxation")
            self._states = {e: states[e] for e in self.client.binding.entities}
            self._derive_support()
            self._seen_states = deepcopy(self._states)
            # A delayed durable commit does not fabricate a new observation.
            self._obs = replace(self._obs, ambiguous=False, ha_usable=True, ha_health=observed.mono)
            self._frame = None

    def _drain_recovery_events(self):
        if (self.client.binding.profile.observation_rule != "continuous-events"
                or callable(self.client._observe_recovery)):
            return
        # A pong or irrelevant event is not an empty queue. Drain to actual
        # idle, with a bound; route safety events through the ordinary adapter
        # hook so foreign/off/guard cancellation is never consumed silently.
        for _ in range(128):
            self.poll_events(timeout=.001)
            if not self.client.stream_healthy or self.client._last_receive_idle:
                return
        self.client.disconnect()
        # A bounded queue drain reset is loss of continuity evidence, not
        # foreign intent. Events already processed still enforce safety rules.

    def _cache_effects(self, states, *, include_list):
        if not self._support.effects:
            self._effects, self._selectors = None, {}
            self._effects_invalid = False
            return
        try:
            attrs = [states[e][0]["attributes"] for e in self.client.binding.entities]
            observed = min((states[e][1] for e in self.client.binding.entities), key=lambda m: m.mono)
            if any(states[e][0]["state"] not in ("on", "off") for e in self.client.binding.entities):
                raise AdapterError("device-unreachable")
            selectors = self._selectors
            if include_list:
                lists = [a["effect_list"] for a in attrs]
                if any(not isinstance(values, list) or len(values) > 512 for values in lists):
                    raise AdapterError("size-limit")
                # Validate every observed selector, even one outside intersection.
                for values in lists:
                    for value in values:
                        if not isinstance(value, str):
                            raise AdapterError("size-limit")
                        if any(e in value for e in self.client.binding.observed_entities):
                            raise AdapterError("size-limit")
                        EffectRef("ha:" + revision(["ha", value]), value)
                    if len(set(values)) != len(values):
                        raise AdapterError("size-limit")
                common = set(lists[0]).intersection(*map(set, lists[1:]))
                selectors = {}
                for value in common:
                    key = "ha:" + revision(["ha", value])
                    if key in selectors and selectors[key] != value:
                        raise AdapterError("size-limit")
                    selectors[key] = value
                items = tuple(EffectRef(key, selectors[key]) for key in sorted(selectors))
            elif self._effects:
                items = self._effects.items
            else:
                return
            sentinel = object()
            currents = [a.get("effect", sentinel) for a in attrs]
            known = all(c == currents[0] for c in currents) and currents[0] is not sentinel
            selected = currents[0] if known else None
            if known and selected is not None:
                if not isinstance(selected, str):
                    known = False
                else:
                    if any(e in selected for e in self.client.binding.observed_entities):
                        raise AdapterError("size-limit")
                    selected = EffectRef("ha:" + revision(["ha", selected]), selected)
            current = (EffectCurrent("all", selected),) if known else ()
            candidate = EffectsCache(items, current,
                observed if include_list else self._effects.listed, observed, unknown_current=not known)
            require_fits(candidate.read(self.clock()).envelope(self.config.light))
        except AdapterError as exc:
            if exc.word == "size-limit":
                self._effects_invalid, self._effects, self._selectors = True, None, {}
            elif self._effects:
                self._effects = replace(self._effects, failed=True)
            return
        self._effects_invalid, self._effects, self._selectors = False, candidate, selectors
        if include_list:
            self._list_failed = False
        else:
            self._current_failed = False
        self._effects = replace(self._effects, failed=self._list_failed or self._current_failed)

    def poll_events(self, *, timeout=1):
        """Scheduler hook. Correlate self echoes before foreign cancellation."""
        current = self._fence()
        was_healthy = self.client.stream_healthy
        changes = self.client.poll_events(timeout=timeout)
        if not current():
            return
        if was_healthy and not self.client.stream_healthy:
            self._guard = None
            if self._frame is not None:
                self._cancel_local()
                self._on_foreign()
        guard = self.client.binding.guard
        for entity, observation in changes.items():
            state, at = observation
            if entity == guard:
                # HA may invalidate an independent guard; it never renews it.
                if state["state"] != "off":
                    self._guard = None
                    self._cancel_local()
                    self._on_foreign()
            elif entity in self.client.binding.entities:
                self._states[entity] = observation
                self._consume_states({entity: observation}, event=True)
                if state["state"] not in ("on", "off"):
                    self._obs = replace(self._obs, ha_health=None, ha_usable=False)
        if not changes and guard:
            # A receive failure removes the client's guard; don't retain ours.
            if not self.client.stream_healthy:
                self._guard = None
        if changes and self._states:
            self._derive_support()
            self._cache_effects(self._states, include_list=False)

    def _consume_states(self, states, *, event):
        for entity, observation in states.items():
            previous = self._seen_states.get(entity)
            self._seen_states[entity] = deepcopy(observation)
            changed = previous is not None and previous[0] != observation[0]
            context = observation[0].get("context", {})
            classification = getattr(self.client, "classify", lambda e, s:
                "echo" if self.client.is_echo(e, s) else "unclassified")(entity, observation[0])
            associated = bool(context.get("id") and getattr(self.client, "dedicated_user", None)
                              and context.get("user_id") == self.client.dedicated_user)
            exact = bool(context.get("id") and (entity, context["id"]) in getattr(self.client, "_echoes", ()))
            # Off during an on-run is authoritative even when HA reuses context.
            off = observation[0]["state"] == "off"
            if (self._frame is not None and (event or changed)
                    and (off or observation[0]["state"] in ("unknown", "unavailable")
                         or classification == "foreign"
                         or classification != "echo" and not (associated or exact))):
                self._cancel_local()
                self._on_foreign()

    def _allow(self):
        truth = self.truth()
        if truth.state != "ready":
            raise AdapterError(truth.connection["blocked"] or "device-unreachable")
        if not self._parent_current():
            raise AdapterError("deadline-exceeded")

    def _fields(self, entity, *, colour=None, brightness=None, transition=None):
        attrs = self._states[entity][0]["attributes"]
        modes, features = _entity_support(attrs)
        supported = self._services.get("turn_on", frozenset())
        fields = {}
        if brightness is not None and modes - {"onoff"} and "brightness_pct" in supported:
            fields["brightness_pct"] = brightness
        if transition is not None and features & 32 and "transition" in supported:
            fields["transition"] = transition
        if colour is not None:
            if "ct" in colour and "color_temp" in modes and "color_temp_kelvin" in supported:
                low, high = _kelvin_bounds(attrs)
                kelvin = round(1000000 / colour["ct"])
                if low > high:
                    raise AdapterError("unsupported")
                fields["color_temp_kelvin"] = max(low, min(high, kelvin))
            elif ("hue" in colour and "hs_color" in supported
                    and (modes.intersection({"hs", "xy"}) or "rgb_color" not in supported
                         and modes.intersection({"rgb", "rgbw", "rgbww"}))):
                fields["hs_color"] = [colour["hue"], colour["sat"]]
            elif ("ct" in colour and "hs" in modes and "hs_color" in supported
                    and ("rgb_color" not in supported or not modes.intersection({"rgb", "rgbw", "rgbww", "xy"}))):
                # The inherited endpoint profile, not a second curve engine.
                hue, sat, _ = colorsys.rgb_to_hsv(*_rgb(colour, channels_only=True))
                fields["hs_color"] = [round(hue * 360, 1) % 360, round(sat * 100, 4)]
            elif modes.intersection({"hs", "rgb", "rgbw", "rgbww", "xy"}) and "rgb_color" in supported:
                fields["rgb_color"] = _rgb(colour)
            else:
                raise AdapterError("unsupported")
        return fields

    def _publish(self, samples, settings, effect=None):
        sent = dict(at=self.clock().wall, route="home-assistant", **asdict(settings),
                    effect=asdict(effect) if effect else None, confirmation="response")
        if effect:
            sent["program"] = None
        public = [asdict(s) for s in samples]
        sent = public_times(sent)
        result = dict(sent=dict(sent, frame=revision(dict(sent=sent, samples=public))), samples=public)
        require_fits(dict(contract_version=3, light=self.config.light, frame=result))
        return result

    def _dispatch(self, commands):
        context = self._request_context.context
        deadline = context.deadline
        origin = self._request_context.current
        self._request_context.components = ["not-sent"] * len(commands)
        for service, body in commands:
            self.client.validate_call("POST", "/api/services/light/" + service, body)
        with self._lock:
            self._intent_serial += 1
            serial = self._intent_serial
        current = lambda: origin() and context.is_current() is True and self._intent_serial == serial and self.clock().mono < deadline
        if self._health_due or not fresh(self._obs.ha_health, self.clock().mono, 10):
            self._refresh("health")
        if not self._command.acquire(timeout=max(0, deadline - self.clock().mono)):
            raise AdapterError("deadline-exceeded")
        try:
            if not current():
                raise AdapterError("deadline-exceeded")
            self._dispatch_locked(commands, deadline, current)
        except BaseException:
            self._command.release()
            raise
        current.release = self._command.release
        return current

    def _quarantine(self, *, epoch=None):
        self._cancel_local()
        if epoch is None:
            try:
                epoch = self.client.recovery.quarantine()
            except AdapterError:
                epoch = max(1, self._quarantine_epoch + 1)
        with self._lock:
            self._quarantine_epoch = max(self._quarantine_epoch, epoch)
            self._obs = replace(self._obs, ambiguous=True)

    def _dispatch_locked(self, commands, deadline, current):
        for index, (service, body) in enumerate(commands):
            if not current():
                raise AdapterError("deadline-exceeded")
            self._guard_read(deadline, current)
            self._allow()
            try:
                result = self.client.request("POST", "/api/services/light/" + service, body,
                    deadline=deadline, is_current=lambda: current() and self.truth().state == "ready")
            except Exception:
                self._request_context.components[index] = "uncertain"
                self._quarantine()
                raise AdapterError("ambiguous-command") from None
            self._request_context.components[index] = result.outcome
            if result.outcome == "uncertain":
                self._quarantine(epoch=result.quarantine_epoch)
            if result.error:
                if result.error == "needs-secret":
                    self._cancel_local()
                raise AdapterError(result.error)
            if not current() or self.truth().state != "ready" or result.cancelled:
                raise AdapterError("deadline-exceeded")

    def _complete(self, candidate, current):
        try:
            with self._lock:
                self._check_context(self._request_context.context)
                if not current() or self.truth().state != "ready":
                    raise AdapterError("deadline-exceeded")
                self._frame = deepcopy(candidate)
                return deepcopy(candidate)
        finally:
            current.release()

    @staticmethod
    def _group(entities, fields, service="turn_on"):
        groups = []
        for entity, values in zip(entities, fields):
            existing = next((body for _, body in groups if {k: v for k, v in body.items() if k != "entity_id"} == values), None)
            if existing is not None:
                existing["entity_id"].append(entity)
            else:
                groups.append((service, dict(entity_id=[entity], **values)))
        return groups

    @_mutation()
    def apply_colours(self, frame: ColourFrame):
        self._preflight_guard()
        self._allow()
        if not self.capabilities().colour:
            raise AdapterError("unsupported")
        if not isinstance(frame, ColourFrame):
            raise AdapterError("bad-request")
        _settings(frame.settings)
        entities = self.client.binding.entities
        if (not _number(frame.phase, 0, 1) or frame.phase == 1 or frame.layout_revision is not None or not isinstance(frame.samples, tuple)
                or not 1 <= len(frame.samples) <= MAX_FRAME_SAMPLES
                or any(not hasattr(s, "point") or not hasattr(s, "colour") or not _valid_colour(s.colour) for s in frame.samples)
                or [s.point for s in frame.samples] != [f"entity:{i}" for i in range(len(entities))]
                or self.config.adapter != "pendant" and any(s.colour != frame.samples[0].colour for s in frame.samples)):
            raise AdapterError("bad-request")
        candidate = self._publish(frame.samples, frame.settings)
        # The controller supplies samples and timing; don't invent a native
        # fade from the scene's softness percentage.
        brightness = frame.settings.brightness if self._frame is None or (
            self._frame["sent"]["brightness"] != frame.settings.brightness) else None
        fields = [self._fields(e, colour=s.colour, brightness=brightness)
                  for e, s in zip(entities, frame.samples)]
        current = self._dispatch(self._group(entities, fields))
        return self._complete(candidate, current)

    @_mutation()
    def play_effect(self, effect, settings: PlaySettings):
        self._preflight_guard()
        self._allow()
        _settings(settings)
        if not self._support.effects or self._effects_invalid:
            raise AdapterError("unsupported")
        if not self._effects or not self._effects.list_valid(self.clock()):
            raise AdapterError("cache-stale")
        ref = next((item for item in self._effects.items if item.id == effect), None)
        if ref is None:
            raise AdapterError("bad-request")
        candidate = self._publish((), settings, ref)
        entities = self.client.binding.entities
        fields = [dict(self._fields(e, brightness=settings.brightness), effect=self._selectors[effect]) for e in entities]
        current = self._dispatch(self._group(entities, fields))
        return self._complete(candidate, current)

    @_mutation()
    def update_brightness(self, settings: PlaySettings):
        self._preflight_guard()
        self._allow()
        _settings(settings)
        if not self.capabilities().brightness or not self._frame or not self._frame["sent"]["effect"]:
            raise AdapterError("unsupported")
        effect = EffectRef(**self._frame["sent"]["effect"])
        candidate = self._publish((), settings, effect)
        entities = self.client.binding.entities
        current = self._dispatch(self._group(entities, [self._fields(e, brightness=settings.brightness) for e in entities]))
        return self._complete(candidate, current)

    @_mutation()
    def set_power(self, on, *, colour=None, brightness=200, transition=2, stop=False, brightness_percent=None):
        if self.config.listed_only:
            raise AdapterError("listed-only")
        if (type(on) is not bool or type(stop) is not bool or not _integer(brightness, 1, 254) or not _number(transition, 0, 3600)):
            raise AdapterError("bad-request")
        if colour is not None:
            if (isinstance(colour, dict) and colour.keys() == {"hue", "sat"}
                    and _number(colour["hue"], 0, 720) and round(colour["hue"], 4) == colour["hue"]
                    and _number(colour["sat"], 0, 100) and round(colour["sat"], 4) == colour["sat"]):
                colour = dict(hue=round(round(colour["hue"], 1) % 360, 1), sat=colour["sat"])
            elif not _valid_colour(colour):
                raise AdapterError("bad-request")
        if brightness_percent is not None and not _integer(brightness_percent, 1, 100):
            raise AdapterError("bad-request")
        self._cancel_local()  # Valid Stop/explicit looks cancel before guards or permits
        self._preflight_guard()
        self._allow()
        if not self.capabilities().on_off:
            raise AdapterError("unsupported")
        entities = self.client.binding.entities
        if on:
            fields = [self._fields(e, colour=colour, brightness=brightness/254*100 if brightness_percent is None
                                  else brightness_percent, transition=transition) for e in entities]
        else:
            fields = []
            for entity in entities:
                _, features = _entity_support(self._states[entity][0]["attributes"])
                fields.append(dict(transition=transition) if features & 32
                    and "transition" in self._services.get("turn_off", ()) else {})
        current = self._dispatch(self._group(entities, fields, "turn_on" if on else "turn_off"))
        self._complete(None, current)

    def _preflight_guard(self):
        # Pure truth may be sync-unknown after idle; authoritative dispatch is
        # allowed to refresh through the approved direct read-only interface.
        # Policy/authority/quarantine still precede any I/O.
        context = self._request_context.context
        self._check_context(context)
        fence = self._fence()
        self._request_context.current = lambda: fence() and context.is_current() is True
        obs = self.observe()
        if (self.config.adapter == "hue" and not self.config.listed_only
                and obs.ha_bound and self.client.authorized and not obs.ambiguous
                and not obs.closing):
            self._guard_read(context.deadline, self._request_context.current)

    @_mutation()
    def pairing_start(self):
        if self.config.listed_only:
            raise AdapterError("listed-only")
        if not self._obs.ha_bound:
            raise AdapterError("ha-unbound")
        if not self.client.authorized:
            raise AdapterError("needs-secret")
        if not self.truth().reachable:
            raise AdapterError("device-unreachable")
        return PairingReply(200, True)

    @_snapshot
    def pairing_status(self):
        return bool(self._obs.ha_bound and self.client.authorized)
