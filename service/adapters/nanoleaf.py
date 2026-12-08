"""Nanoleaf OpenAPI v1 adapter; no discovery or import-time I/O.

Inject a private HTTP transport and credential callbacks. The transport maps the
closed relative resources below to its reviewed controller, inserts credentials
without logging URLs, bounds reads to MAX_RAW_BYTES and honors timeout/fences.
Only an explicitly verified Canvas fixture enables temporary per-panel output.
The scheduler calls refresh()/pairing_tick(); all public projections are passive.

Controller integration passes the original DispatchContext to controls and
consumes their returned DispatchResult, cancelling queued frames/retries/looks
via cancel_pending. Every
transport callback must honor is_current. tick() is externally scheduled even
while stopped/offline. The optional direct transport owns bounded request
threads; the adapter never starts another route or retries an uncertain write.
The controller retains quarantine_status() across lifecycle/route changes and
passes it as restore_quarantine on reconstruction. A different process supplies
abortive-close timing only under the reviewed zero-linger transport profile.
Writes also require an injected durable recovery journal and a recoverable
transport. See reconcile() for ordering/relaxation and bulk-evidence providers.
"""

import colorsys
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from functools import wraps
import fcntl
import json
import ipaddress
import math
import os
import re
import socket
import struct
import threading
import time
import uuid
import weakref
from typing import Protocol

from .base import (
    Adapter, AdapterConfig, AdapterError, AdapterSnapshot, ColourFrame,
    DispatchContext, DispatchRecord, DispatchResult, QuarantineState, ReconciliationSnapshot,
    EffectCurrent, EffectRef, Effects,
    EffectsCache, Layout, LayoutCache, MAX_FRAME_SAMPLES, MAX_RAW_BYTES, Moment,
    PairingReply, PlaySettings, RouteObservation, Sample, Support, capabilities,
    check_private_json_depth, connection_truth, public_time, public_times, require_fits, revision, valid_text,
)

# Reviewed Nanoleaf admission allowance, inside the caller's original budget.
MIN_RESPONSE_ALLOWANCE = 1.0
RELAXATION_WINDOW = 5.0
_PROCESS_INSTANCE = uuid.uuid4().hex
# Keep journal leases until process exit, including across adapter replacement.
# Lock a stable sidecar inode: the journal itself is atomically replaced.
_JOURNAL_LOCKS = []


@dataclass(frozen=True)
class HTTPReply:
    status: int
    body: bytes = field(default=b"", repr=False)
    retry_after: float | None = None
    # Private transport attestation: complete response from the bound controller,
    # never a proxy/intermediary. Status alone is deliberately insufficient.
    controller_response: bool = False
    warnings: tuple = field(default=(), repr=False)


@dataclass(frozen=True)
class QuarantineEpoch:
    number: int
    through: int
    kinds: frozenset
    outputs: frozenset
    binding: tuple = field(repr=False)


@dataclass(frozen=True)
class AbortEvidence:
    linger_zero: bool
    wrappers_closed: bool
    descriptor_closed: bool
    never_reused: bool
    fallback_close: bool = False

    @property
    def verified(self):
        return all(value is True for value in (self.linger_zero, self.wrappers_closed,
                                              self.descriptor_closed, self.never_reused))


class RecoveryJournal:
    """Private crash journal. Parent directory must already exist and be private.

    No credentials, URLs or raw responses are stored. save() returns only after
    the replacement AND its directory entry are fsynced. Inject a separate path
    per physical output binding; a missing/invalid journal never retires work.
    In-process adapter reconstruction must reuse this same journal instance:
    a second instance cannot reacquire its process-lifetime sidecar lease.
    """

    def __init__(self, path):
        self.path = os.fspath(path)
        descriptor = os.open(self.path + '.lock', os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except Exception:
            os.close(descriptor)
            raise AdapterError('ambiguous-command') from None
        _JOURNAL_LOCKS.append(descriptor)

    def load(self):
        try:
            with open(self.path, 'rb') as source:
                raw = source.read(MAX_RAW_BYTES + 1)
                check_private_json_depth(raw)
                return _json(raw)
        except FileNotFoundError:
            return None

    def save(self, value):
        data = json.dumps(value, allow_nan=False, separators=(',', ':')).encode()
        if len(data) > MAX_RAW_BYTES:
            raise ValueError('recovery-capacity')
        temporary = self.path + '.' + uuid.uuid4().hex
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as target:
            target.write(data)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary, self.path)
        directory = os.open(os.path.dirname(os.path.abspath(self.path)), os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return True


class _SnapshotLock:
    """Defer local cancellation hooks until the outermost snapshot unlocks."""

    def __init__(self):
        self._mutex, self._local = threading.RLock(), threading.local()

    def acquire(self, *args, **kwargs):
        acquired = self._mutex.acquire(*args, **kwargs)
        if acquired:
            self._local.depth = getattr(self._local, 'depth', 0) + 1
        return acquired

    def release(self):
        self._local.depth -= 1
        callbacks = getattr(self._local, 'callbacks', []) if self._local.depth == 0 else []
        if callbacks:
            self._local.callbacks = []
        self._mutex.release()
        for callback in callbacks:
            callback()

    def defer(self, callback):
        if getattr(self._local, 'depth', 0):
            if not hasattr(self._local, 'callbacks'):
                self._local.callbacks = []
            self._local.callbacks.append(callback)
        else:
            callback()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *_):
        self.release()


class SocketHTTPTransport:
    """Direct numeric-address HTTP, fresh socket per request, no library retries.

    No proxy, redirects, DNS, connection pool or socket file wrappers. The small
    bounded parser accepts only unambiguous Content-Length responses (or 204).
    Unsupported framing fails closed. Production commissioning still supplies
    the reviewed address, credential custody and installed-firmware fixtures.
    """
    recovery_capable = True

    def __init__(self, address='127.0.0.1', port=16021):
        parsed = None
        try:
            parsed = ipaddress.ip_address(address)
        except (ValueError, TypeError):
            pass
        if parsed is None or not _integer(port, 1, 65535):
            raise AdapterError('bad-request')
        self._address = parsed
        self._port = port

    def begin_request(self, method, resource, **kwargs):
        return _SocketRequest(self, method, resource, **kwargs)

    def request(self, method, resource, **kwargs):
        pending = self.begin_request(method, resource, **kwargs)
        reply = pending.wait(kwargs['timeout'])
        if reply is None:
            pending.abort()
            raise TransportFailure(may_have_sent=True)
        return reply


class _SocketRequest:
    def __init__(self, transport, method, resource, *, credential, body, timeout, is_current):
        self._done, self._mutex = threading.Event(), threading.Lock()
        self._socket, self._aborted, self._linger = None, False, False
        self._fallback_close = False
        self._reply, self._failure = None, None
        def run():
            sent = False
            try:
                family = socket.AF_INET6 if transport._address.version == 6 else socket.AF_INET
                wire = socket.socket(family, socket.SOCK_STREAM)
                with self._mutex:
                    self._socket = wire
                    wire.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
                    self._linger = struct.unpack('ii', wire.getsockopt(socket.SOL_SOCKET, socket.SO_LINGER, 8)) == (1, 0)
                    if not self._linger or self._aborted:
                        raise TransportFailure(may_have_sent=False)
                wire.settimeout(timeout)
                wire.connect((str(transport._address), transport._port))
                if not is_current():
                    raise AdapterError('deadline-exceeded')
                allowed = {('GET', '/state'), ('GET', '/panelLayout'), ('GET', '/effects'),
                           ('GET', '/effects/select'), ('PUT', '/state'), ('PUT', '/effects')}
                pairing = (method, resource) == ('POST', '/api/v1/new')
                if (method, resource) not in allowed and not pairing:
                    raise AdapterError('unsupported')
                if not pairing and (not isinstance(credential, bytes)
                                    or not re.fullmatch(rb'[A-Za-z0-9_-]{1,256}', credential)):
                    raise AdapterError('not-paired')
                path = resource if pairing else '/api/v1/' + credential.decode('ascii') + resource
                payload = b'' if body is None else json.dumps(body, allow_nan=False, separators=(',', ':')).encode()
                if len(payload) > MAX_RAW_BYTES:
                    raise AdapterError('size-limit')
                host = '[' + str(transport._address) + ']' if family == socket.AF_INET6 else str(transport._address)
                header = (method + ' ' + path + ' HTTP/1.1\r\nHost: ' + host + '\r\nConnection: close\r\n'
                          + 'Content-Type: application/json\r\nContent-Length: ' + str(len(payload)) + '\r\n\r\n').encode()
                if not is_current():
                    raise AdapterError('deadline-exceeded')
                sent = True  # sendall failure may have sent a prefix
                wire.sendall(header + payload)
                raw = b''
                while b'\r\n\r\n' not in raw:
                    part = wire.recv(4096)
                    if not part or len(raw) + len(part) > 16384:
                        raise ValueError()
                    raw += part
                headers, payload = raw.split(b'\r\n\r\n', 1)
                lines = headers.split(b'\r\n')
                match = re.fullmatch(rb'HTTP/1\.[01] ([1-5][0-9][0-9]) [\x20-\x7e]*', lines[0])
                if not match:
                    raise ValueError()
                status, fields = int(match[1]), {}
                for line in lines[1:]:
                    name, value = line.split(b':', 1)
                    name, value = name.lower(), value.strip()
                    if not re.fullmatch(rb'[a-z0-9-]+', name) or name in fields:
                        raise ValueError()
                    fields[name] = value
                if b'transfer-encoding' in fields:
                    raise ValueError()
                length = fields.get(b'content-length', b'0' if status == 204 else b'')
                if not re.fullmatch(rb'[0-9]{1,9}', length):
                    raise ValueError()
                size = int(length)
                if size > MAX_RAW_BYTES or status == 204 and size != 0:
                    raise ValueError()
                while len(payload) < size:
                    part = wire.recv(min(4096, size - len(payload)))
                    if not part:
                        raise ValueError()
                    payload += part
                if len(payload) != size:
                    raise ValueError()
                retry = fields.get(b'retry-after', b'')
                retry = float(retry) if re.fullmatch(rb'[0-9]{1,9}', retry) else None
                self._reply = HTTPReply(status, payload, retry, controller_response=True)
                # Only a complete, validated exchange gets FIN. An uncertain
                # write still needs abortive closure for later relaxation.
                normal = method != 'PUT' or NanoleafAdapter._classify(self._reply, resource) != 'uncertain'
                if method in ('GET', 'POST') and status in (200, 201):
                    _json(payload)
                if normal:
                    with self._mutex:
                        if not self._aborted:
                            wire.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 0, 0))
                            self._linger = False
                            wire.close()
            except AdapterError as error:
                self._failure = AdapterError(error.word)
            except Exception:
                self._failure = TransportFailure(may_have_sent=sent)
            finally:
                try:
                    self.abort()
                finally:
                    self._done.set()
        self._thread = threading.Thread(target=run, daemon=True, name='nanoleaf-http')
        self._thread.start()

    def wait(self, timeout):
        if not self._done.wait(max(0, timeout)):
            return None
        if self._failure is not None:
            raise self._failure
        return self._reply

    def abort(self):
        request_thread = threading.current_thread() is self._thread
        with self._mutex:
            already_aborted = self._aborted
            self._aborted = True
            if self._socket is not None and self._socket.fileno() != -1:
                if not already_aborted:
                    try:
                        # Keep the fd valid until the request thread leaves recv:
                        # timeout-mode recv may poll fd -1 if close races it.
                        # SHUT_RD wakes even a later recv without sending a FIN;
                        # zero-timeout linger makes the subsequent close RST-only.
                        self._socket.shutdown(socket.SHUT_RD)
                    except OSError:
                        pass  # unconnected/already shut down; still needs close
                if request_thread:
                    self._socket.close()
        # The request thread closes in finally; never wait on it with the mutex
        # held, or wait on ourselves when this is that finally block.
        if not request_thread and not self._done.wait(1):
            with self._mutex:
                if self._socket is not None and self._socket.fileno() != -1:
                    self._fallback_close = True
                    self._socket.close()
        with self._mutex:
            return AbortEvidence(self._linger, True,
                                 self._socket is not None and self._socket.fileno() == -1,
                                 True, fallback_close=self._fallback_close)


def _control(method):
    """Carry the original receipt context and return every outcome explicitly."""
    @wraps(method)
    def run(self, *args, context=None, **kwargs):
        operation = dict(components=[], kinds=set(), cancelled=False,
                         generation=self._generation, context=context)
        value, error = None, None
        try:
            if self.config.listed_only:
                raise AdapterError("listed-only")
            if method.__name__ == "set_power" and kwargs.get("stop") is True:
                self.invalidate()
                operation["cancelled"] = True
                operation["generation"] = self._generation
            self._check_context(context)
            if method.__name__ == 'set_power' and not operation['cancelled']:
                self.invalidate()
                operation['cancelled'] = True
                operation['generation'] = self._generation
            finish_current = self._fence(context)
            self._accept(finish_current, context.deadline)
            value = method(self, *args, deadline=context.deadline, operation=operation, **kwargs)
            self._accept(finish_current, context.deadline)
        except AdapterError as failure:
            error = failure.word
            if (error == "deadline-exceeded" and not isinstance(failure, _LocalSkip)
                    and any(state == "accepted" for _, state in operation["components"])):
                self.invalidate()
        except Exception:
            error = "internal"
            if operation["components"]:
                self.invalidate()
        with self._lock:
            result = self._report(operation, error=error, value=value)
            self._dispatch_report = result  # diagnostic only; callers use result
            return result
    return run


def _snapshot(method):
    @wraps(method)
    def read(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return read


class TransportFailure(Exception):
    """Value-free transport outcome. False requires proof no bytes were sent."""

    def __init__(self, *, may_have_sent):
        self.may_have_sent = may_have_sent is not False
        super().__init__("transport-failure")


class _IOFailure(AdapterError):
    """A real failed observation, distinct from local refusal or HTTP status."""


class _DeferredRequest(AdapterError):
    """A definite throttle/server reply; it is not evidence of lost transport."""


class _LocalSkip(AdapterError):
    """Permit/pacing refusal, distinct from an expired transmitted command."""


class _DrainDeadline(AdapterError):
    """Caller has finished; its connection still owns the transport permit."""


# These closed v1 endpoints document no non-fatal warning identifiers. Keep the
# allowlist empty until a documented identifier/code pair receives review.
_WARNING_CODES = {}
_UNKNOWN_WARNING = "nanoleaf-warning-unknown"


class HTTPTransport(Protocol):
    def begin_request(self, method, resource, *, credential, body, timeout, is_current):
        """Return a nonblocking handle with wait(seconds) and abort().

        wait returns None only while a request remains unresolved. It never
        closes a connection on the caller's deadline. abort returns verified
        AbortEvidence; its socket was opened with SO_LINGER(1,0), all wrappers
        close, the descriptor closes, and the connection is never reused.
        timeout includes the caller's remaining budget plus the 30s drain.
        The recovery_capable flag attests this reviewed transport profile;
        concrete per-connection abort evidence is still checked at recovery.
        """
        ...

    def request(self, method, resource, *, credential, body, timeout,
                is_current) -> HTTPReply:
        """Never log/capture credential, raw replies, URLs or exceptions.

        Recheck is_current immediately before sending. No redirect, retry,
        discovery, proxy fallback or unbounded response reads are allowed.
        Authenticated resources are suffixes of /api/v1/<private credential>;
        /api/v1/new is the complete unauthenticated pairing path. Keep the
        separately supplied credential out of every diagnostic and capture.
        Refuse canceled work before I/O with AdapterError. For a proven connect
        failure before sending raise TransportFailure(may_have_sent=False).
        Other transport exceptions conservatively mean a write may have acted.
        Set HTTPReply.controller_response only for a complete application reply
        from the reviewed bound controller; intermediaries cannot attest it.
        """
        ...

    def reconciliation_barrier(self, through, *, timeout, is_current) -> bool:
        """Private verified completion barrier for all writes through an ordinal.

        Return True only with installed-transport/firmware ordering proof. A
        drained HTTP socket, elapsed time or later GET alone is insufficient.
        This is a transport integration hook, never a new Nanoleaf endpoint.
        """
        ...


def _number(value, low, high):
    return (type(value) in (int, float) and low <= value <= high
            and (type(value) is int or math.isfinite(value)))


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def _rounded(value):
    result = round(value, 4)
    return 0 if result == 0 else result


def _json(raw):
    if not isinstance(raw, bytes) or len(raw) > MAX_RAW_BYTES:
        raise AdapterError("size-limit")
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError()
            result[key] = value
        return result
    def invalid(_):
        raise ValueError()
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=invalid)
        # Reject escaped lone surrogates, including in otherwise unused fields.
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return value
    except (ValueError, UnicodeError, RecursionError, OverflowError):
        pass
    raise AdapterError("bad-request")  # do not retain raw JSON in exception context


class ControllerLane:
    """Share per physical controller: HTTP 2/s, bulk 1/s, one in flight.

    No retry/replay queue. The scheduler coalesces frames and schedules routine
    polls (>=5s) outside this lane. wait is injectable for deterministic clocks.
    """

    def __init__(self, clock, wait=time.sleep):
        self.clock, self.wait = clock, wait
        self._lock = threading.Lock()
        self._http = self._bulk = self._blocked = float("-inf")
        self._failures = 0
        self._observation_waiting = threading.Event()
        self._retained = None
        self._owner = None
        self._observers = weakref.WeakSet()
        self._observation_due = lambda: any(adapter._health_due() for adapter in tuple(self._observers))

    def call(self, operation, *, deadline, is_current, bulk=False, observation=False,
             write=False, urgent=False):
        if observation:
            self._observation_waiting.set()
        # Observations skip rather than queue. Controls wait outside snapshots,
        # bounded by the original deadline, checking obsolete generations each
        # time. A reentrant call cannot wait for itself.
        while True:
            reserved = write and not urgent and (self._observation_waiting.is_set() or self._observation_due())
            if not reserved and self._lock.acquire(blocking=False):
                break
            if (not write or self._owner == threading.get_ident() or self._retained is not None
                    or not is_current() or self.clock().mono >= deadline):
                raise _LocalSkip('deadline-exceeded')
            self.wait(min(.01, deadline - self.clock().mono))
        self._owner = threading.get_ident()
        try:
            now = self.clock().mono
            ready = max(now, self._http, self._blocked, self._bulk if bulk else now)
            if (ready >= deadline or write and deadline - ready < MIN_RESPONSE_ALLOWANCE
                    or not is_current()):
                raise _LocalSkip("deadline-exceeded")
            if ready > now:
                self.wait(ready - now)
            now = self.clock().mono
            if (now < ready or now >= deadline or write and deadline - now < MIN_RESPONSE_ALLOWANCE
                    or not is_current()):
                raise AdapterError("deadline-exceeded")
            self._http = now + .5
            if bulk:
                self._bulk = now + 1
            if observation:
                self._observation_waiting.clear()
            return operation(deadline - now)
        finally:
            if self._retained is None:
                self._owner = None
                self._lock.release()

    def retain(self, owner):
        self._retained = owner

    def release_drain(self, owner):
        if self._retained is owner:
            self._retained = None
            self._owner = None
            self._lock.release()

    def failed(self, retry_after=None):
        delay = (min(retry_after, 60) if _number(retry_after, 0, float("inf"))
                 else (1, 2, 4, 8, 16, 30)[min(self._failures, 5)])
        self._failures += 1
        self._blocked = self.clock().mono + delay

    def succeeded(self):
        self._failures = 0


# Manufacturer values. Canvas masters AND passive control squares emit light.
# Shapes with unverified footprints remain represented but cannot enable Canvas
# spatial output.
SHAPES = {0: "triangle", 1: "accessory", 2: "square", 3: "square", 4: "square",
          7: "hexagon", 8: "triangle", 9: "mini-triangle", 12: "accessory",
          14: "hexagon", 16: "point", 17: "line", 18: "line",
          19: "accessory", 20: "accessory"}

# Vendor OpenAPI v1 §3.3, Layout Data (shapeType / Side Length):
# https://nanoleaf.atlassian.net/wiki/spaces/nlapid/pages/2789310530
# Firmware >=5 reports zero; use the documented nominal in native layout units.
# N/A accessories (1,12) have no scalar nominal. Type15 uses its documented
# short edge (33.5; long edge58); its asymmetric footprint stays unknown and
# non-renderable, so the scalar never fabricates a regular polygon.
VENDOR_SIDE_LENGTHS = {
    0: 150, 2: 100, 3: 100, 4: 100, 7: 67, 8: 134, 9: 67,
    14: 134, 15: 33.5, 16: 11, 17: 154, 18: 77,
    19: 11, 20: 11, 29: 50, 30: 180, 31: 180, 32: 180,
}


class _InvalidLayout(Exception):
    pass


def panel_layout(raw, global_orientation):
    """Convert native Cartesian centers and panel CCW angles to screen axes.

    Returns geometry, normalized path, and whether every footprint is supported.
    The zero square has axis-aligned edges; the zero triangle points up. These
    footprint conventions require firmware evidence before spatial activation.
    """
    def number(value, low=-65535, high=65535):
        if not _number(value, low, high):
            raise _InvalidLayout()
        result = _rounded(value)
        if not low <= result <= high:
            raise _InvalidLayout()
        return result

    if (not isinstance(raw, dict) or not isinstance(global_orientation, dict)
            or not isinstance(raw.get("positionData"), list)):
        raise _InvalidLayout()
    rows = raw["positionData"]
    if len(rows) > 256:
        raise AdapterError("size-limit")
    if not rows or not _integer(raw.get("numPanels"), 1, 256) or raw["numPanels"] != len(rows):
        raise _InvalidLayout()
    native_size = raw.get("sideLength")
    size = number(native_size, 0)
    if native_size != 0 and size < .0001:
        raise _InvalidLayout()
    # Global rotation is clockwise on screen; panel o is independently CCW.
    angle = _rounded(number(global_orientation.get("value")) % 360) % 360
    panels, ids = [], set()
    safe = True
    for row in rows:
        if (not isinstance(row, dict) or not _integer(row.get("panelId"), 0, 65535)
                or row["panelId"] in ids or not _integer(row.get("shapeType"), 0, 65535)):
            raise _InvalidLayout()
        ids.add(row["panelId"])
        shape = SHAPES.get(row["shapeType"], "unknown")
        nominal = VENDOR_SIDE_LENGTHS.get(row["shapeType"])
        side = size if native_size > 0 else nominal if nominal is not None else 1
        source = "device" if native_size > 0 else "nominal" if nominal is not None else "placeholder"
        emitting = shape not in ("accessory", "unknown")
        safe = safe and shape in ("square", "triangle", "mini-triangle", "hexagon", "accessory")
        panels.append(dict(id=row["panelId"], x=number(row.get("x")), y=-number(row.get("y")),
                           orientation=_rounded(-number(row.get("o")) % 360) % 360,
                           side_length=side, side_source=source, shape=shape, renderable=emitting))
    panels.sort(key=lambda panel: panel["id"])
    emitting = [panel for panel in panels if panel["renderable"]]
    if not emitting:
        # Unknown/accessory-only observations are retained informationally.
        geometry = dict(type="nanoleaf", global_orientation=angle, panels=panels)
        return geometry, dict(rule="clockwise-v1", coordinate_space="normalized-device",
                             aspect=1, points=[]), False

    def rotate(x, y, degrees):
        a = math.radians(degrees)
        return x * math.cos(a) - y * math.sin(a), x * math.sin(a) + y * math.cos(a)

    corners = []
    for panel in emitting:
        side, shape = panel["side_length"], panel["shape"]
        if shape == "square":
            local = [(x * side / 2, y * side / 2) for x, y in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
        elif shape in ("triangle", "mini-triangle", "hexagon"):
            count = 6 if shape == "hexagon" else 3
            radius = side if count == 6 else side / math.sqrt(3)
            local = [rotate(0, -radius, i * 360 / count) for i in range(count)]
        elif shape == "line":
            local = [(-side / 2, 0), (side / 2, 0)]
        else:
            local = [(0, 0)]
        for x, y in local:
            x, y = rotate(x, y, panel["orientation"])
            corners.append((panel["x"] + x, panel["y"] + y))
    cx = (min(x for x, _ in corners) + max(x for x, _ in corners)) / 2
    cy = (min(y for _, y in corners) + max(y for _, y in corners)) / 2
    def global_point(x, y):
        x, y = rotate(x - cx, y - cy, angle)
        return x + cx, y + cy
    corners = [global_point(x, y) for x, y in corners]
    left, top = min(x for x, _ in corners), min(y for _, y in corners)
    width = max(x for x, _ in corners) - left
    height = max(y for _, y in corners) - top
    aspect = _rounded(width / height) if width and height else 1
    if not .0001 <= aspect <= 65535:
        raise _InvalidLayout()
    points = []
    for panel in emitting:
        x, y = global_point(panel["x"], panel["y"])
        x = _rounded((x - left) / width) if width else .5
        y = _rounded((y - top) / height) if height else .5
        if not 0 <= x <= 1 or not 0 <= y <= 1:
            raise _InvalidLayout()
        phase = math.atan2((x - .5) * aspect, -(y - .5)) / (2 * math.pi) % 1
        if x == y == .5:
            phase = 0
        points.append(dict(id=f"panel:{panel['id']}", x=x, y=y,
                           position=_rounded(phase) % 1, placed="device"))
    points.sort(key=lambda point: (point["position"], int(point["id"][6:])))
    return (dict(type="nanoleaf", global_orientation=angle, panels=panels),
            dict(rule="clockwise-v1", coordinate_space="normalized-device", aspect=aspect, points=points), safe)


def _colour(colour):
    return isinstance(colour, dict) and (
        colour.keys() == {"ct"} and _integer(colour["ct"], 153, 500)
        or colour.keys() == {"hue", "sat"} and _number(colour["hue"], 0, 359.999999)
        and _number(colour["sat"], 0, 100) and round(colour["hue"], 1) == colour["hue"]
        and round(colour["sat"], 4) == colour["sat"])


def _settings(value):
    if (not isinstance(value, PlaySettings) or not isinstance(value.program, str)
            or not re.fullmatch(r"[a-z0-9-]{1,24}", value.program)
            or not _integer(value.brightness, 1, 100) or not _integer(value.round, 2, 3600)
            or not _integer(value.offset, 0, 359) or not _integer(value.transition, 0, 100)
            or value.plays not in ("loop", "pingpong") or value.direction not in ("forward", "reverse")):
        raise AdapterError("bad-request")


def colour_rgb(colour):
    """Inherited xy-srgb-d65-v1 endpoint conversion, full master brightness."""
    if "hue" in colour:
        rgb = colorsys.hsv_to_rgb(colour["hue"] / 360, colour["sat"] / 100, 1)
    else:
        t = 1000000 / colour["ct"]
        x = (-.2661239e9 / t**3 - .2343580e6 / t**2 + .8776956e3 / t + .179910
             if t <= 4000 else -3.0258469e9 / t**3 + 2.1070379e6 / t**2 + .2226347e3 / t + .240390)
        y = (-1.1063814*x**3 - 1.34811020*x**2 + 2.18555832*x - .20219683 if t <= 2222
             else -.9549476*x**3 - 1.37418593*x**2 + 2.09137015*x - .16748867 if t <= 4000
             else 3.0817580*x**3 - 5.87338670*x**2 + 3.75112997*x - .37001483)
        X, Y, Z = x / y, 1, (1 - x - y) / y
        linear = [max(0, v) for v in (3.2404542*X - 1.5371385*Y - .4985314*Z,
                                     -.9692660*X + 1.8760108*Y + .0415560*Z,
                                     .0556434*X - .2040259*Y + 1.0572252*Z)]
        scale = max(1, *linear)
        linear = [v / scale for v in linear]
        rgb = [12.92*v if v <= .0031308 else 1.055*v**(1/2.4) - .055 for v in linear]
    return tuple(round(255 * v) for v in rgb)


def recovery_bindings(config, reviewed_panels):
    """Current physical identity and exact pre-upgrade compatibility binding.

    Keep the allowlist explicit: display/commissioning flags must never bind
    safety state. The runtime manifest separately fences endpoints/devices.
    Never guess old flag values when accepting a legacy journal.
    """
    panels = sorted(reviewed_panels)
    return (revision([config.physical_identity(), 'direct', panels]),
            revision([asdict(config), 'direct', panels]))


class NanoleafAdapter(Adapter):
    """Direct controller adapter. HA routing belongs to the separate HA adapter.

    reviewed_panels is the private explicit emitting membership. verified_canvas
    must remain false until a real rotated layout AND installed-firmware bulk
    fixture confirm this transform/envelope. Synthetic tests cannot enable it.
    Neither observation nor discovery changes that gate or the allowed output set.
    """

    def __init__(self, config: AdapterConfig, *, transport: HTTPTransport, clock,
                 load_credential=None, store=None, lane=None, wait=time.sleep,
                 reviewed_panels=(), verified_canvas=False, is_current=lambda: True,
                 passive_allowed=True, orientation_confirmed=False,
                 cancel_pending=lambda generation, epoch: None,
                 bulk_reconciler=None, warning_sink=lambda code: None,
                 restore_quarantine=None, recovery_store=None, process_instance=None,
                 end_playback=lambda generation, end: None,
                 recovery_sink=lambda entry: None):
        if (config.adapter != "nanoleaf" or config.mode != "direct"
                or type(verified_canvas) is not bool or type(passive_allowed) is not bool
                or type(orientation_confirmed) is not bool
                or process_instance is not None and not valid_text(process_instance, byte_limit=96)
                or restore_quarantine is not None and not isinstance(restore_quarantine, QuarantineEpoch)
                or len(reviewed_panels) > 256 or len(set(reviewed_panels)) != len(reviewed_panels)
                or any(not _integer(pid, 0, 65535) for pid in reviewed_panels)):
            raise AdapterError("bad-request")
        self.config, self.clock = config, clock
        self._lock = _SnapshotLock()
        self._transport, self._load, self._store = transport, load_credential, store
        self._lane = lane or ControllerLane(clock, wait)
        self._credential = None
        self._loaded = False
        self._generation, self._lease = 0, is_current
        self._obs = RouteObservation(selected="direct")
        self._layout = self._effects = self._frame = None
        self._layout_reason = self._effects_reason = None
        self._selectors = {}
        self._spatial_safe = False
        self._reviewed = frozenset(reviewed_panels)
        self._verified_canvas, self._passive = verified_canvas, passive_allowed
        self._job = None
        self._state = self._state_observed = None
        self._orientation_confirmed = orientation_confirmed
        self._cancel_pending, self._bulk_reconciler = cancel_pending, bulk_reconciler
        self._warning_sink = warning_sink
        self._end_playback, self._recovery_sink = end_playback, recovery_sink
        self._process_instance = process_instance or f'{_PROCESS_INSTANCE}:{os.getpid()}'
        self._started = self.clock()
        self._dispatch_report = DispatchResult('not-sent', error='deadline-exceeded')
        self._dispatch_records = []
        self._reconciliation = None
        self._epoch_dispatches = ()
        self._ordinal = self._epoch_number = 0
        self._epoch = self._reconciled = None
        self._attempted = {}
        self._recovery_store = recovery_store
        self._recovery_unreadable = False
        self._persistence_lock = threading.Lock()
        self._retirements = self._saved_retirements = 0
        self._retirement_at = None
        self._persistence_only_epoch = None
        self._persistence_dirty = False
        self._work = {}
        self._draining = None
        self._relax_after = None
        self._close_through = 0
        self._suspicions = 0
        self._last_suspicion = self._last_suspicion_mono = None
        self._recovery_events = []
        self._monitor = None
        self._last_recovery = None
        self._intent = {}
        self._run_brightness = None
        self._run_effect = None
        self._ownership_lost = False
        # A due poll reserves capacity even when no poll thread got the permit.
        # Multiple logical clients may share a lane; keep all reservations.
        if restore_quarantine is not None:
            if (restore_quarantine.outputs != self._reviewed
                    or restore_quarantine.binding != self._binding()
                    or not _integer(restore_quarantine.number, 1, 2**63 - 1)
                    or not _integer(restore_quarantine.through, 1, 2**63 - 1)
                    or not restore_quarantine.kinds
                    or not restore_quarantine.kinds <= {"power", "effect", "bulk"}):
                raise AdapterError("bad-request")
            self._epoch = restore_quarantine
            self._epoch_number, self._ordinal = restore_quarantine.number, restore_quarantine.through
            self._obs = replace(self._obs, ambiguous=True)
        self._restore_recovery()
        self._lane._observers.add(self)

    def _health_due(self):
        return (self._credential is not None and self._epoch is None
                and self._obs.selected == 'direct' and not self._obs.closing
                and self.clock().mono - self._attempted.get('health', float('-inf')) >= 6)

    def _recovery_binding(self):
        return recovery_bindings(self.config, self._reviewed)[0]

    def _restore_recovery(self):
        if self._recovery_store is None:
            return
        try:
            value = self._recovery_store.load()
            if value is None:
                return
            first_panels = (isinstance(value, dict) and bool(self._reviewed)
                            and value.get('binding') in recovery_bindings(self.config, ())
                            and 'epoch' in value and value['epoch'] is None and value.get('work') == []
                            and 'monitor' in value and value['monitor'] is None)
            if (not isinstance(value, dict) or not _integer(value.get('version'), 1, 2)
                    or (value.get('binding') not in recovery_bindings(self.config, self._reviewed) and not first_panels)
                    or not _integer(value.get('ordinal'), 0, 2**63 - 1)
                    or not _integer(value.get('epoch_number'), 0, 2**63 - 1)
                    or not isinstance(value.get('work'), list) or len(value['work']) > 256):
                raise ValueError()
            # Known legacy fields remain optional; unknown fields never enter
            # a writer that could discard a newer build's recovery evidence.
            keys = {'version', 'binding', 'ordinal', 'epoch_number', 'clearance', 'epoch', 'work', 'monitor'}
            if value['version'] == 2:
                keys |= {'process', 'closed_through', 'suspicions', 'last_suspicion', 'events'}
            else:
                keys.add('disabled')
            if value.keys() - keys:
                raise ValueError()
            self._ordinal = max(self._ordinal, value['ordinal'])
            self._epoch_number = max(self._epoch_number, value['epoch_number'])
            if value['version'] == 2:
                if (not valid_text(value.get('process'), byte_limit=96)
                        or not _integer(value.get('suspicions'), 0, 2**63 - 1)
                        or not _integer(value.get('closed_through'), 0, self._ordinal)):
                    raise ValueError()
                self._suspicions = value['suspicions']
                self._close_through = value['closed_through']
                self._last_suspicion = value.get('last_suspicion')
                if self._last_suspicion is not None:
                    if not _number(self._last_suspicion, 0, float('inf')):
                        raise ValueError()
                    # The wall stamp records the incident, but is no verified
                    # cross-process elapsed-time proof. Conservatively count
                    # restart as the last suspicion on a fresh monotonic clock.
                    self._last_suspicion_mono = self._started.mono
                elif self._suspicions:
                    raise ValueError()
                events = value.get('events')
                if (not isinstance(events, list) or len(events) > 32
                        or any(not isinstance(e, dict) or set(e) != {'code', 'light', 'k', 'epoch'}
                               or e['code'] != 'nanoleaf-suspected-late-write'
                               or e['light'] != self.config.light
                               or not _integer(e['k'], 1, 2**63 - 1)
                               or not _integer(e['epoch'], 1, self._epoch_number) for e in events)):
                    raise ValueError()
                self._recovery_events = events
            clearance = value.get('clearance')
            if clearance is not None:
                if (not isinstance(clearance, dict)
                        or clearance.keys() - {'epoch', 'method', 'violation', 'observed'}
                        or not _integer(clearance.get('epoch'), 1, self._epoch_number)
                        or clearance.get('method') not in ('cleared by relaxation', 'proof-based')
                        or clearance.get('violation') not in (None, 'suspected late-write violation')
                        or not self._valid_target(clearance.get('observed'))):
                    raise ValueError()
                self._last_recovery = clearance
                if value['version'] == 1 and clearance.get('violation') is not None:
                    # Legacy journals predate process identity/backoff. Their
                    # first load in this implementation starts a fresh window.
                    self._suspicions = 1
                    self._last_suspicion, self._last_suspicion_mono = self._started.wall, self._started.mono
            for record in value['work']:
                if (not isinstance(record, dict) or record.keys() != {'ordinal', 'kind', 'target'}
                        or not _integer(record.get('ordinal'), 1, self._ordinal)
                        or record.get('kind') not in ('power', 'effect', 'bulk')
                        or not self._valid_target(record.get('target'))
                        or record['ordinal'] in self._work):
                    raise ValueError()
                self._work[record['ordinal']] = record
            monitor = value.get('monitor')
            if monitor is not None:
                if (not isinstance(monitor, dict) or monitor.keys() - {'targets', 'intent', 'baseline'}
                        or not isinstance(monitor.get('targets'), list)
                        or not 0 <= len(monitor['targets']) <= 256
                        or any(not self._valid_target(t) for t in monitor['targets'])
                        or not self._valid_target(monitor.get('intent'))):
                    raise ValueError()
                baseline = monitor.get('baseline', monitor['intent'])
                if not self._valid_target(baseline):
                    raise ValueError()
                self._monitor = dict(targets=monitor['targets'], baseline=baseline,
                                     until=self.clock().mono + 600)
                if value['version'] == 1 and self._suspicions:
                    self._monitor['targets'] = []  # the legacy incident already consumed its command
                self._intent = monitor['intent']
            if self._work or value.get('epoch') is not None:
                saved = value.get('epoch')
                kinds = frozenset(record['kind'] for record in self._work.values())
                if self._epoch is not None:
                    kinds |= self._epoch.kinds
                if saved is not None:
                    if (not isinstance(saved, dict) or saved.keys() != {'number', 'through', 'kinds'}
                            or not _integer(saved.get('number'), 1, self._epoch_number)
                            or not _integer(saved.get('through'), 1, self._ordinal)
                            or not isinstance(saved.get('kinds'), list) or not saved['kinds']
                            or not set(saved['kinds']) <= {'power', 'effect', 'bulk'}):
                        raise ValueError()
                    kinds |= frozenset(saved['kinds'])
                if saved is None or self._epoch is not None and self._epoch.number > saved['number']:
                    self._epoch_number += 1
                else:
                    self._epoch_number = max(self._epoch_number, saved['number'])
                self._epoch = QuarantineEpoch(self._epoch_number, self._ordinal, kinds,
                                              self._reviewed, self._binding())
                self._obs = replace(self._obs, ambiguous=True)
                # The reviewed profile sets zero linger before connect: process
                # exit closes its sockets abortively. Reconstruction in the SAME
                # process cannot assume this for work without closure evidence.
                # This implementation only creates v2 markers. An exclusively
                # owned legacy v1 binding belongs to the pre-upgrade process.
                different_process = value['version'] == 1 or value['process'] != self._process_instance
                verified_closed = value.get('closed_through', 0) >= self._ordinal
                if (getattr(self._transport, 'recovery_capable', False) is True
                        and (different_process and value['ordinal'] >= self._ordinal or verified_closed)):
                    self._close_through = self._ordinal
                    self._relax_after = self._started.mono + self._suspicion_window()
        except Exception:
            self._recovery_unreadable = True
            reject = getattr(self._recovery_store, 'reject', None)
            if callable(reject):
                reject()
            self._relax_after = None
            self._close_through = 0
            self._epoch_number += 1
            self._ordinal = max(1, self._ordinal)
            self._epoch = QuarantineEpoch(self._epoch_number, self._ordinal,
                                          frozenset({'power', 'effect', 'bulk'}),
                                          self._reviewed, self._binding())
            self._obs = replace(self._obs, ambiguous=True)

    def _persist(self):
        if self._recovery_store is None:
            raise AdapterError('unsupported')
        try:
            if self._recovery_unreadable:
                raise ValueError()
            with self._persistence_lock:
                with self._lock:
                    epoch = self._epoch
                    persistence_only = (epoch is not None and epoch.number == self._persistence_only_epoch
                                        and not self._work and self._draining is None)
                    retirements = self._retirements
                    value = dict(version=2, binding=self._recovery_binding(), ordinal=self._ordinal,
                                 epoch_number=self._epoch_number, process=self._process_instance,
                                 closed_through=self._close_through, suspicions=self._suspicions,
                                 last_suspicion=self._last_suspicion, events=deepcopy(self._recovery_events),
                                 clearance=deepcopy(self._last_recovery),
                                 epoch=None if epoch is None or persistence_only else dict(number=epoch.number,
                                       through=epoch.through, kinds=sorted(epoch.kinds)),
                                 work=deepcopy(list(self._work.values())),
                                 monitor=None if self._monitor is None else
                                 dict(targets=deepcopy(self._monitor['targets']), intent=deepcopy(self._intent),
                                      baseline=deepcopy(self._monitor['baseline'])))
                if self._recovery_store.save(value) is not True:
                    raise ValueError()
                with self._lock:
                    self._saved_retirements = retirements
                    self._persistence_dirty = False
                    if persistence_only and self._epoch is epoch and not self._work and self._draining is None:
                        self._epoch = None
                        self._persistence_only_epoch = None
                        self._obs = replace(self._obs, ambiguous=False)
        except Exception:
            # A failed durable marker blocks further output, including after a
            # failed retirement. Never hide a potentially effective dispatch.
            with self._lock:
                if self._epoch is None:
                    self._epoch_number += 1
                    self._ordinal = max(1, self._ordinal)
                    kinds = frozenset(record['kind'] for record in self._work.values()) or frozenset({'power'})
                    self._epoch = QuarantineEpoch(self._epoch_number, self._ordinal, kinds,
                                                  self._reviewed, self._binding())
                    self._persistence_only_epoch = self._epoch.number
                self._persistence_dirty = True
                self._obs = replace(self._obs, ambiguous=True)
                self.invalidate()
            raise AdapterError('ambiguous-command') from None

    def _suspicion_window(self):
        return max(RELAXATION_WINDOW, min(2 ** min(self._suspicions, 8) * RELAXATION_WINDOW, 600))

    def _reset_suspicions(self):
        if (self._last_suspicion_mono is not None
                and self.clock().mono - self._last_suspicion_mono >= 86400):
            self._suspicions = 0

    def _recoverable(self):
        return (self._recovery_store is not None
                and callable(getattr(self._transport, 'begin_request', None))
                and (callable(getattr(self._transport, 'reconciliation_barrier', None))
                     or getattr(self._transport, 'recovery_capable', False) is True))

    def _valid_target(self, target):
        if (not isinstance(target, dict) or not target or target.keys() - {'on', 'brightness', 'effect', 'pixels'}
                or 'on' in target and type(target['on']) is not bool
                or 'brightness' in target and not _integer(target['brightness'], 0, 100)
                or 'effect' in target and not valid_text(target['effect'], byte_limit=96)):
            return False
        if 'pixels' in target:
            pixels = target['pixels']
            if (not isinstance(pixels, list) or len(pixels) != len(self._reviewed)
                    or any(not isinstance(row, list) or len(row) != 4
                           or not _integer(row[0], 0, 65535)
                           or any(not _integer(v, 0, 255) for v in row[1:]) for row in pixels)
                    or [row[0] for row in pixels] != sorted(self._reviewed)):
                return False
        return True

    def _binding(self):
        return self.config, self._obs.selected, self._reviewed

    @_snapshot
    def dispatch_status(self):
        return self._dispatch_report

    @_snapshot
    def quarantine_status(self):
        """Private lifecycle handoff; the controller owns durable preservation."""
        return self._epoch

    def _report(self, operation, *, error=None, value=None):
        components = tuple(operation["components"])
        states = [item[1] for item in components]
        outcome = ("uncertain" if "uncertain" in states else
                   "accepted" if states and len(states) == operation.get("expected")
                   and all(s == "accepted" for s in states) else
                   "known-partial" if "accepted" in states else
                   "definitely-rejected" if "definitely-rejected" in states else
                   "accepted" if error is None else "not-sent")
        cancelled = operation["cancelled"] or operation.get("generation", self._generation) != self._generation
        epoch = operation.get('epoch', self._epoch.number if self._epoch else None)
        if outcome == 'uncertain':
            word = self.truth().connection['blocked']
            error, cancelled = word if word in ('syncing', 'sync-unknown') else 'ambiguous-command', True
        elif outcome == 'accepted' and error not in (None, 'deadline-exceeded', 'internal'):
            error = 'internal'  # proven acceptance survives a local completion fault
        if outcome == 'known-partial' and all(s == 'accepted' for s in states):
            states.append('not-sent')
        for ordinal, state in components:
            previous = next((r for r in self._dispatch_records if r.ordinal == ordinal), None)
            record = DispatchRecord(ordinal, epoch or self._epoch_number, state,
                                    self._draining is not None and self._draining['operation'] is operation,
                                    previous.late_reply if previous else False)
            self._dispatch_records = [r for r in self._dispatch_records if r.ordinal != ordinal] + [record]
        self._dispatch_records = self._dispatch_records[-256:]
        return DispatchResult(outcome, cancelled, epoch, error, tuple(states),
                              frame=deepcopy(value) if error is None and isinstance(value, dict) else None,
                              pairing=value if error is None and isinstance(value, PairingReply) else None)

    @_snapshot
    def _result(self, outcome='accepted', *, error=None, cancelled=False, frame=None):
        return DispatchResult(outcome, cancelled, self._epoch.number if self._epoch else None,
                              error, frame=deepcopy(frame))

    def _check_context(self, context):
        if (not isinstance(context, DispatchContext) or not callable(context.is_current)
                or not _number(context.deadline, 0, float('1e100'))):
            raise AdapterError('deadline-exceeded')
        try:
            valid = context.is_current() is True
        except Exception:
            valid = False
        if not valid or self.clock().mono >= context.deadline:
            raise AdapterError('deadline-exceeded')

    def invalidate(self):
        """Controller cancels a generation/lease; never auto-resume queued work."""
        with self._lock:
            self._generation += 1
            self._job = None
            self._frame = None
            self._state = self._state_observed = None
            self._run_brightness = None
            self._run_effect = None
            generation = self._generation
            epoch = self._epoch.number if self._epoch else None
        # Controller hook is bounded, local cancellation only; no transport I/O.
        def cancel():
            try:
                self._cancel_pending(generation, epoch)
            except Exception:
                pass  # generation fencing remains authoritative
        self._lock.defer(cancel)

    def _fence(self, context=None):
        with self._lock:
            generation, binding = self._generation, self._binding()
        def current():
            try:
                with self._lock:
                    return (generation == self._generation and binding == self._binding()
                            and self._obs.selected == "direct" and self._lease() is True
                            and (context is None or context.is_current() is True)
                            and not self._obs.closing)
            except Exception:
                return False
        return current

    def _load_authority(self, current, deadline):
        if self._loaded:
            return
        try:
            candidate = self._load() if self._load else None
        except Exception:
            raise AdapterError('device-unreachable') from None
        with self._lock:
            self._accept(current, deadline)
            self._loaded = True
            if isinstance(candidate, bytes) and re.fullmatch(rb'[A-Za-z0-9_-]{1,256}', candidate):
                self._credential = candidate

    def _accept(self, current, deadline):
        if not current() or self.clock().mono >= deadline:
            raise AdapterError("deadline-exceeded")

    @_snapshot
    def observe(self):
        return self._obs

    @property
    def verified_direct(self):
        return False  # public verification query applies to direct Sky only

    @_snapshot
    def snapshot(self):
        epoch = self._epoch
        quarantine = None if epoch is None else QuarantineState(
            epoch.number, 'direct', tuple(f'panel:{pid}' for pid in sorted(epoch.outputs)),
            self._epoch_dispatches or tuple(sorted(self._work)) or (epoch.through,), epoch.binding)
        return AdapterSnapshot(self._obs, self._generation, quarantine,
                               deepcopy(self._reconciliation), tuple(self._dispatch_records))

    @_snapshot
    def connection_refusal(self, *, mode, fallback):
        if self.config.listed_only:
            return 'listed-only'
        if mode not in ('direct', 'home-assistant') or type(fallback) is not bool:
            return 'bad-request'
        if mode == 'home-assistant' or fallback:
            return 'ha-unbound'
        return None

    @_snapshot
    def configure_connection(self, *, mode, fallback):
        refusal = self.connection_refusal(mode=mode, fallback=fallback)
        if refusal:
            return self._result('not-sent', error=refusal)
        self.config = replace(self.config, mode=mode, fallback=fallback)
        return self._result()

    @_snapshot
    def clear_frame(self):
        if self.config.listed_only:
            return self._result('not-sent', error='listed-only')
        self._frame = None
        return self._result()

    @_snapshot
    def cancel(self):
        if self.config.listed_only:
            return self._result('not-sent', error='listed-only')
        self.invalidate()
        return self._result(cancelled=True)

    @_snapshot
    def publish_frame(self, frame, *, context=None):
        if self.config.listed_only:
            return self._result('not-sent', error='listed-only')
        try:
            self._check_context(context)
            current = self._fence(context)
            self._accept(current, context.deadline)
            receipt = deepcopy(self._frame)
            candidate, previous = deepcopy(frame), deepcopy(receipt)
            if (previous is None or not isinstance(candidate, dict) or candidate.keys() != {'sent', 'samples'}
                    or not isinstance(candidate['sent'], dict)):
                raise AdapterError('bad-request')
            program = candidate['sent'].get('program')
            if not isinstance(program, str) or not re.fullmatch(r'[a-z0-9-]{1,24}', program):
                raise AdapterError('bad-request')
            previous['sent']['program'] = program
            sent = {k: v for k, v in previous['sent'].items() if k != 'frame'}
            previous['sent']['frame'] = revision(dict(sent=sent, samples=previous['samples']))
            if candidate != previous:
                raise AdapterError('bad-request')
            require_fits(dict(contract_version=3, light=self.config.light, frame=candidate))
            self._accept(current, context.deadline)
            if self._frame != receipt:
                raise AdapterError('deadline-exceeded')
            self._frame = candidate
            return self._result(frame=candidate)
        except AdapterError as error:
            return self._result('not-sent', error=error.word)

    @_snapshot
    def effect_list_valid(self, *, at):
        return bool(self._effects and self._effects_reason is None and self._effects.list_valid(at))

    @_snapshot
    def truth(self, *, at=None):
        return connection_truth(self.config, self.observe(), at or self.clock())

    @_snapshot
    def capabilities(self, *, at=None):
        now = at or self.clock()
        # No independent whole-light colour command exists in the closed surface.
        colour = self._uniform_ready(now)
        recoverable = self._recoverable()
        support = Support(on_off=self._obs.supported and recoverable,
                          colour=self._obs.supported and colour and recoverable,
                          effects=self._obs.supported and recoverable and self._effects_reason != "size-limit",
                          spatial=self._spatial_safe and recoverable)
        return capabilities(self.config, self.truth(at=now), support,
                            self.read_layout(at=now).status == "ready",
                            self._effects is not None and self._effects.list_valid(now)
                            and self._effects_reason != "size-limit")

    @_snapshot
    def read_layout(self, *, at=None):
        if not self._passive and self.config.listed_only:
            result = Layout("unavailable", reason="listed-only")
        elif self._obs.selected == "home-assistant":
            result = Layout("unsupported", reason="home-assistant")
        elif not self._obs.supported:
            result = Layout("unsupported", reason="not-supported")
        elif not self._obs.direct_paired:
            result = Layout("unavailable", reason="not-paired")
        elif self._layout_reason:
            result = Layout("unavailable", reason=self._layout_reason)
        elif self._layout:
            result = self._layout.read(at or self.clock())
            if self._layout.geometry["global_orientation"] != 0 and not self._orientation_confirmed:
                result = Layout("unavailable", reason="orientation-unconfirmed")
        else:
            result = Layout("unavailable", reason="device-unreachable")
        return deepcopy(result)

    @_snapshot
    def read_effects(self, *, at=None):
        if not self._passive and self.config.listed_only:
            result = Effects("unavailable", reason="listed-only")
        elif not self._obs.direct_paired:
            result = Effects("unavailable", reason="not-paired")
        elif self._effects_reason:
            result = Effects("unavailable", reason=self._effects_reason)
        elif self._effects:
            result = self._effects.read(at or self.clock())
        else:
            result = Effects("unavailable", reason="device-unreachable")
        return deepcopy(result)

    @_snapshot
    def read_frame(self):
        return dict(contract_version=3, light=self.config.light, frame=deepcopy(self._frame))

    @_snapshot
    def _revoke(self):
        self.invalidate()
        self._credential = None
        self._obs = replace(self._obs, direct_paired=False, direct_health=None,
                            checked_at=public_time(self.clock().wall))
        self._layout = self._effects = None
        self._selectors = {}
        self._spatial_safe = False

    def _request(self, method, resource, *, body=None, deadline, current,
                 credential=None, bulk=False, pairing=False,
                 validate=lambda: None, operation=None, started=lambda: None):
        allowed = {("GET", "/state"), ("GET", "/panelLayout"), ("GET", "/effects"),
                   ("GET", "/effects/select"), ("PUT", "/state"), ("PUT", "/effects")}
        if (method, resource) not in allowed and not (pairing and (method, resource) == ("POST", "/api/v1/new")):
            raise AdapterError("unsupported")
        mutation = method != "GET" and not pairing
        if (mutation or pairing) and self.config.listed_only:
            raise AdapterError("listed-only")
        operation = operation if operation is not None else dict(components=[], kinds=set(), cancelled=False)
        component = None
        kind = "bulk" if bulk else "power" if resource == "/state" else "effect"
        def send(timeout):
            with self._lock:
                self._accept(current, deadline)
                if mutation:
                    self._allow()
                    if not self._recoverable():
                        raise AdapterError('unsupported')
                    validate()
                    self._ordinal += 1
                    component = len(operation["components"])
                    operation["components"].append((self._ordinal, "uncertain"))
                    operation["kinds"].add(kind)
                    self._work[self._ordinal] = dict(ordinal=self._ordinal, kind=kind,
                                                     target=self._target(resource, body, bulk))
                else:
                    component = None
            if mutation:
                # Durable potentially-effective mark precedes ALL transmission.
                try:
                    self._persist()
                except AdapterError:
                    ordinal = operation['components'][component][0]
                    operation['components'][component] = (ordinal, 'not-sent')
                    self._retire(ordinal)
                    raise
                # Durable I/O consumes the caller's budget too. Never begin a
                # request with less than the reviewed response allowance.
                try:
                    with self._lock:
                        timeout = deadline - self.clock().mono
                        if timeout < MIN_RESPONSE_ALLOWANCE:
                            raise _LocalSkip('deadline-exceeded')
                        self._accept(current, deadline)
                        self._allow()
                        validate()
                except AdapterError:
                    ordinal = operation['components'][component][0]
                    operation['components'][component] = (ordinal, 'not-sent')
                    self._retire(ordinal)
                    raise
            started()
            # The permit spans outcome classification as well as bounded I/O.
            # No next writer can slip between an uncertain reply and quarantine.
            return self._exchange(method, resource, credential=credential, body=body,
                                  timeout=timeout, current=current, deadline=deadline,
                                  pairing=pairing, mutation=mutation,
                                  operation=operation, component=component)
        return self._lane.call(send, deadline=deadline, is_current=current, bulk=bulk,
                               observation=method == "GET", write=mutation,
                               urgent=mutation and resource == '/state' and body.get('on', {}).get('value') is False)

    def _exchange(self, method, resource, *, credential, body, timeout, current,
                  deadline, pairing, mutation, operation, component):
        failure = None
        pending = None
        try:
            options = dict(credential=credential, body=body,
                           is_current=lambda: current() and self.clock().mono < deadline)
            if mutation:
                pending = self._transport.begin_request(method, resource, timeout=timeout + 30, **options)
                reply = pending.wait(max(0, deadline - self.clock().mono))
                if reply is None:
                    drain = dict(request=pending, until=deadline + 30, operation=operation,
                                 component=component, resource=resource, binding=self._binding())
                    self._draining = drain
                    self._lane.retain(drain)
                    self._quarantine(operation)
                    raise _DrainDeadline(self.truth().connection['blocked'] or 'ambiguous-command')
            else:
                reply = self._transport.request(method, resource, timeout=timeout, **options)
        except _DrainDeadline:
            raise
        except AdapterError:
            # Transport AdapterError is ONLY a proven refusal before any I/O.
            if component is not None:
                ordinal = operation["components"][component][0]
                operation["components"][component] = (ordinal, "not-sent")
                self._retire(ordinal)
            raise
        except TransportFailure as error:
            failure = error.may_have_sent
        except Exception:
            failure = True
        if failure is not None:
            self._lane.failed()
            if pairing and method == "POST" and failure:
                self._job = None
            if mutation and component is not None:
                ordinal = operation["components"][component][0]
                operation["components"][component] = (ordinal, "uncertain" if failure else "not-sent")
                if failure:
                    if pending is not None:
                        self._closed_for_relaxation(pending, deadline + 30, ordinal)
                    self._quarantine(operation)
                    raise AdapterError(self.truth().connection["blocked"] or "ambiguous-command")
                self._retire(ordinal)
            raise _IOFailure("device-unreachable")
        valid = (isinstance(reply, HTTPReply) and _integer(reply.status, 100, 599)
                 and reply.controller_response is True and isinstance(reply.body, bytes)
                 and (not mutation or len(reply.body) <= MAX_RAW_BYTES))
        if mutation:
            # OpenAPI v1 state/select/display writes acknowledge with empty 204.
            # Known controller 400/401/403/404 replies reject these endpoints.
            # A 2xx with junk, generic 429/5xx or intermediary is not an outcome.
            outcome = self._classify(reply, resource)
            ordinal = operation["components"][component][0]
            operation["components"][component] = (ordinal, outcome)
            if outcome == "uncertain":
                self._lane.failed(reply.retry_after if valid else None)
                if pending is not None:
                    self._closed_for_relaxation(pending, self.clock().mono, ordinal)
                self._quarantine(operation)
                raise AdapterError(self.truth().connection["blocked"] or "ambiguous-command")
            self._retire(ordinal)
        if not valid:
            if pairing and method == "POST":
                self._job = None
            raise _IOFailure("device-unreachable")
        if reply.status in (401, 403):
            if not pairing:
                with self._lock:
                    if current():
                        self._revoke()
            raise AdapterError("not-paired")
        if not current() or self.clock().mono >= deadline:
            operation["cancelled"] = mutation
            raise AdapterError("deadline-exceeded")
        if reply.status == 429 or reply.status >= 500:
            self._lane.failed(reply.retry_after)
            if pairing and method == "POST" and reply.status >= 500:
                self._job = None
            raise _DeferredRequest("device-unreachable")
        if reply.status not in (200, 201, 204):
            raise AdapterError("bad-request" if reply.status == 400 else "unsupported")
        self._lane.succeeded()
        # No documented warning vocabulary exists for these closed v1 endpoints.
        # Unknown warnings map to one predefined code; never interpolate input.
        if isinstance(reply.warnings, tuple):
            for warning in reply.warnings[:8]:
                key = warning if type(warning) is str and len(warning) <= 32 else None
                code = _WARNING_CODES.get(key, _UNKNOWN_WARNING)
                try:
                    self._warning_sink(code)
                except Exception:
                    pass  # logging cannot change acknowledged application success
        return _json(reply.body) if method == "GET" or pairing else None

    @staticmethod
    def _classify(reply, resource):
        valid = (isinstance(reply, HTTPReply) and _integer(reply.status, 100, 599)
                 and reply.controller_response is True and isinstance(reply.body, bytes)
                 and len(reply.body) <= MAX_RAW_BYTES)
        if valid and reply.status == 204 and reply.body == b'':
            return 'accepted'
        # Vendor OpenAPI v1 state endpoint documents 422 as invalid parameter;
        # 400/401/403/404 are request/auth/resource rejection on these endpoints.
        # Their error payload is not an acknowledgement schema: complete bound
        # controller errors reject with or without a body. 422 on effects is
        # deliberately NOT inferred from /state's documented semantics.
        # https://nanoleaf.atlassian.net/wiki/spaces/nlapid/pages/2789310530
        if valid and (reply.status in (400, 401, 403, 404)
                      or resource == '/state' and reply.status == 422):
            return 'definitely-rejected'
        return 'uncertain'

    def _retire(self, ordinal):
        # Coalesce retirement into the next write, idle tick or clean close.
        # Until that fsync succeeds, a crash conservatively retains the marker.
        with self._lock:
            if self._work.pop(ordinal, None) is not None:
                self._retirements += 1
                self._retirement_at = self.clock().mono
            closing = self._obs.closing
        if closing:
            self._persist()

    def _flush_retirements(self):
        with self._lock:
            dirty = (self._persistence_dirty or self._retirements != self._saved_retirements
                     and self._retirement_at is not None and self.clock().mono - self._retirement_at >= 3)
        if dirty:
            self._persist()

    def close(self):
        """Fence controls and durably retire known outcomes before clean exit.

        The controller quiesces calls first. Uncertain work is preserved; the
        journal's exclusive lease remains held until this process exits.
        """
        with self._lock:
            self._obs = replace(self._obs, closing=True)
            self.invalidate()
        if self._draining is not None:
            self._closed_for_relaxation(self._draining['request'], self.clock().mono,
                                        self._draining['operation']['components'][self._draining['component']][0])
            self._drain()
        if self._recovery_store is not None:
            rejected = getattr(self._recovery_store, 'rejected', None)
            if not (callable(rejected) and rejected()):
                self._persist()

    @staticmethod
    def _target(resource, body, bulk):
        if resource == '/state':
            return {key: value['value'] for key, value in body.items()}
        if not bulk:
            return dict(on=True, effect=body['select'])
        words = [int(value) for value in body['write']['animData'].split()]
        return dict(on=True, effect='*Static*',
                    pixels=[words[i:i+1] + words[i+2:i+5] for i in range(1, len(words), 7)])

    def _closed_for_relaxation(self, pending, after, through, *, acknowledged=False):
        try:
            evidence = pending.abort()
            # A complete known outcome has no unresolved request left to abort.
            # Its verified graceful close is sufficient; uncertain requests
            # still require every abortive-close property, including linger.
            if (isinstance(evidence, AbortEvidence)
                    and (evidence.verified or acknowledged and evidence.wrappers_closed is True
                         and evidence.descriptor_closed is True and evidence.never_reused is True)):
                self._relax_after = max(self._relax_after or float('-inf'),
                                        self.clock().mono + RELAXATION_WINDOW, after + RELAXATION_WINDOW)
                self._close_through = max(self._close_through, through)
        except Exception:
            pass  # unverified closure can never enable relaxation

    def _drain(self):
        drain = self._draining
        if drain is None:
            return
        reply, terminal = None, False
        try:
            reply = drain['request'].wait(0)
        except Exception:
            terminal = True
        if reply is None and not terminal and self.clock().mono < drain['until']:
            return
        acknowledged = False
        if reply is not None:
            operation, component = drain['operation'], drain['component']
            ordinal = operation['components'][component][0]
            operation['components'][component] = (ordinal, self._classify(reply, drain['resource']))
            acknowledged = operation['components'][component][1] != 'uncertain'
            if acknowledged:
                self._retire(ordinal)
            operation['cancelled'] = True
            with self._lock:
                self._dispatch_report = self._report(operation, error='deadline-exceeded')
                self._dispatch_records = [replace(r, draining=False, late_reply=True) if r.ordinal == ordinal else r
                                          for r in self._dispatch_records]
            if (isinstance(reply, HTTPReply) and reply.controller_response is True
                    and reply.status in (401, 403) and drain['binding'] == self._binding()):
                self._revoke()
        through = drain['operation']['components'][drain['component']][0]
        self._closed_for_relaxation(drain['request'], self.clock().mono, through,
                                    acknowledged=acknowledged)
        self._draining = None
        with self._lock:
            self._dispatch_records = [replace(r, draining=False) if r.ordinal == through else r
                                      for r in self._dispatch_records]
        self._lane.release_drain(drain)
        try:
            self._persist()
        except AdapterError:
            pass  # the original pre-send durable marker still requires recovery

    def _quarantine(self, operation):
        with self._lock:
            self._start_quarantine(operation)
        try:
            self._persist()
        except AdapterError:
            pass  # never turn sent uncertainty into a proven pre-send refusal

    def _start_quarantine(self, operation):
        """Snapshot-lock-only transition; the caller persists outside the lock."""
        prior_dispatches = self._epoch_dispatches if self._epoch is not None else ()
        if self._close_through < self._ordinal:
            self._relax_after = None
        self._epoch_number += 1
        kinds = operation['kinds'] | (self._epoch.kinds if self._epoch else set())
        self._epoch = QuarantineEpoch(self._epoch_number, self._ordinal, frozenset(kinds),
                                      self._reviewed, self._binding())
        self._persistence_only_epoch = None
        self._epoch_dispatches = tuple(sorted(set(prior_dispatches) | set(self._work)
                                             | {n for n, state in operation['components'] if state == 'uncertain'}))
        self._obs = replace(self._obs, ambiguous=True)
        operation['epoch'], operation['cancelled'] = self._epoch.number, True
        self.invalidate()

    def reconcile(self, *, epoch, context=None):
        """Scheduler-only recovery, independent of the cancelled playback fence.

        A reviewed completion barrier OR A7's named relaxation admits a complete
        evidence observation. The latter requires verified abortive closure and
        S=5s (or A9's backed-off window), separately from an ordering proof.
        A new process's start supplies conservative zero-linger close timing;
        in-process reconstruction still requires verified closure or a barrier.
        """
        try:
            self._check_context(context)
        except AdapterError as error:
            return self._result('not-sent', error=error.word)
        if type(epoch) is not int or epoch < 1:
            return self._result('not-sent', error='bad-request')
        with self._lock:
            requested_epoch, epoch, credential = epoch, self._epoch, self._credential
        if epoch is None or requested_epoch != epoch.number:
            return self._result('not-sent', error='ambiguous-command')
        if (epoch is None or credential is None or self._draining is not None
                or self.config.listed_only and not self._passive):
            return self._result('not-sent', error='ambiguous-command' if credential else 'not-paired')
        def current():
            try:
                with self._lock:
                    return (self._epoch is epoch and self._binding() == epoch.binding
                            and self._obs.selected == "direct" and not self._obs.closing
                            and not self._obs.external_sync and self._obs.guard_known
                            and context.is_current() is True
                            and self._lease() is True)
            except Exception:
                return False
        deadline = context.deadline
        clearing_work = None
        barrier = getattr(self._transport, "reconciliation_barrier", None)
        if not current():
            return self._result('not-sent', error='deadline-exceeded')
        try:
            ordered = False
            if callable(barrier):
                ordered = self._lane.call(
                    lambda timeout: barrier(epoch.through, timeout=timeout, is_current=current),
                    deadline=deadline, is_current=current, observation=True)
            relaxed = (ordered is not True
                       and self._close_through >= epoch.through
                       and self._relax_after is not None and self.clock().mono >= self._relax_after)
            if ordered is not True and not relaxed:
                return self._result('not-sent', error='ambiguous-command')
            # The complete evidence row starts AFTER the verified close + S.
            state = self._request("GET", "/state", credential=credential, deadline=deadline, current=current)
            normalized = self._validate_state(state)
            effect = self._request("GET", "/effects/select", credential=credential,
                                   deadline=deadline, current=current)
            if (not valid_text(effect, byte_limit=96)
                    or effect.startswith("*") and effect not in ("*Solid*", "*Static*")):
                return self._result('not-sent', error='ambiguous-command')
            # Whole-controller state NEVER reports the individual panel pixels.
            # Only an installed-firmware-specific completion/observation provider
            # can supply complete normalized samples. No default provider exists.
            samples = ()
            if "bulk" in epoch.kinds:
                if self._bulk_reconciler is None:
                    return self._result('not-sent', error='ambiguous-command')
                samples = self._lane.call(
                    lambda timeout: self._bulk_reconciler(epoch, timeout=timeout, is_current=current),
                    deadline=deadline, is_current=current, observation=True)
                if (not isinstance(samples, tuple) or len(samples) != len(epoch.outputs)
                        or any(not isinstance(s, Sample) or not _colour(s.colour) for s in samples)
                        or {s.point for s in samples} != {f"panel:{pid}" for pid in epoch.outputs}):
                    return self._result('not-sent', error='ambiguous-command')
            now = self.clock()
            with self._lock:
                self._accept(current, deadline)
                self._state, self._state_observed = normalized[:2], now
                ref = None if effect in ("*Solid*", "*Static*") else self._effect(effect)
                self._reconciled = dict(state=normalized, current=EffectCurrent("all", ref), samples=deepcopy(samples))
                self._reconciled.update(clearance='cleared by relaxation' if relaxed else 'proof-based', epoch=epoch.number)
                if self._effects:
                    self._effects = self._current(self._effects, effect, now)
                self._obs = replace(self._obs, direct_paired=True,
                                    direct_health=now.mono, checked_at=public_time(now.wall))
                self._attempted.update(health=now.mono, current=now.mono)
                observed = self._observation_target(normalized, effect, samples)
                self._reconciliation = ReconciliationSnapshot(
                    epoch.number, now, epoch.through, deepcopy(observed), ordered is True,
                    True, True, True, cleared_by_relaxation=relaxed)
                if relaxed:
                    targets = ([deepcopy(row['target']) for row in self._work.values()]
                               + (deepcopy(self._monitor['targets']) if self._monitor else []))
                    # Preserve consumed commands and the triggering baseline
                    # across re-clearance; unchanged observations cannot recur.
                    self._monitor = dict(targets=targets[:256], baseline=observed, until=now.mono + 600)
                    self._intent = observed
                self._last_recovery = dict(epoch=epoch.number,
                                          method='cleared by relaxation' if relaxed else 'proof-based',
                                          observed=self._observation_target(normalized, effect, samples))
                self._epoch = None
                clearing_work = self._work
                self._work = {}
                # Retain close/window evidence for a failed durable clearance.
                # A newer suspicion owns its own timer; an older callback must
                # never restore its timer over that newer epoch.
                self._obs = replace(self._obs, ambiguous=False)
                self._frame = None
                # No frame receipt, replay, fallback or automatic resume.
            # Retire the durable marker AFTER the atomic in-memory clear. A
            # crash here conservatively restores the old pending marker. No
            # callback may clear a newer epoch while waiting on journal I/O.
            self._persist()
            return self._result()
        except AdapterError as error:
            if clearing_work is not None:
                with self._lock:
                    # This was a real uncertain epoch, not a storage-only
                    # failure. A later successful save alone cannot clear it.
                    self._persistence_only_epoch = None
                    self._work.update(clearing_work)
                    if self._epoch is not None:
                        self._epoch = replace(self._epoch, kinds=self._epoch.kinds | epoch.kinds)
            return self._result('not-sent', error=error.word)
        except Exception:
            return self._result('not-sent', error='internal')

    @staticmethod
    def _observation_target(state, effect, samples=()):
        result = dict(on=state[0], brightness=state[1], effect=effect)
        if samples:
            result['pixels'] = [[int(s.point[6:]), *colour_rgb(s.colour)]
                                for s in sorted(samples, key=lambda s: int(s.point[6:]))]
        return result

    @staticmethod
    def _matches(target, observed):
        return bool(target) and all(key in observed and value == observed[key] for key, value in target.items())

    def _diagnose(self):
        monitor = self._monitor
        if monitor is None or self._draining is not None or self._credential is None:
            return
        if self.clock().mono > monitor['until']:
            self._monitor = None
            self._persist()
            return
        # Own cadence: staggered routine polls cannot postpone this complete
        # evidence row indefinitely. Its reads also renew routine poll starts.
        last = self._attempted.get('diagnostic', monitor['until'] - 600)
        if self.clock().mono - last < 5:
            return
        with self._lock:
            binding, intent, observed_epoch = self._binding(), deepcopy(self._intent), self._epoch
        # A diagnostic observation outlives its own safety cancellation, but
        # cannot span a new intent, binding, epoch, or ownership restriction.
        def current():
            with self._lock:
                return (self._monitor is monitor and self._epoch is observed_epoch and self._binding() == binding
                        and self._intent == intent and self._lease() is True
                        and not self._obs.closing and not self._obs.external_sync and self._obs.guard_known)
        deadline = self.clock().mono + 3
        surface = 'health'
        try:
            state = self._request('GET', '/state', credential=self._credential, deadline=deadline, current=current,
                                  started=lambda: self._attempted.update(diagnostic=self.clock().mono, health=self.clock().mono))
            normalized = self._validate_state(state)
            with self._lock:
                self._accept(current, deadline)
                self._commit_health(normalized, self.clock())
            surface = 'current'
            effect = self._request('GET', '/effects/select', credential=self._credential, deadline=deadline, current=current,
                                   started=lambda: self._attempted.update(current=self.clock().mono))
            with self._lock:
                self._accept(current, deadline)
                self._commit_effect_ownership(effect)
            if not valid_text(effect, byte_limit=96) or effect.startswith('*') and effect not in ('*Solid*', '*Static*'):
                return
            samples = ()
            if any('pixels' in target for target in monitor['targets']):
                if self._bulk_reconciler is None:
                    return
                epoch = QuarantineEpoch(self._epoch_number, self._ordinal, frozenset({'bulk'}), self._reviewed, self._binding())
                samples = self._lane.call(lambda timeout: self._bulk_reconciler(epoch, timeout=timeout, is_current=current),
                                          deadline=deadline, is_current=current, observation=True)
                if (not isinstance(samples, tuple) or len(samples) != len(self._reviewed)
                        or any(not isinstance(s, Sample) or not _colour(s.colour) for s in samples)
                        or {s.point for s in samples} != {f'panel:{pid}' for pid in self._reviewed}):
                    return
            observed = self._observation_target(normalized, effect, samples)
            with self._lock:
                self._accept(current, deadline)
                if monitor is not self._monitor:
                    return
                matched = [target for target in monitor['targets']
                           if self._matches(target, observed) and not self._matches(target, monitor['baseline'])]
                violation = (bool(matched) and any(key in observed and value != observed[key]
                                                   for key, value in self._intent.items()))
                monitor['baseline'] = deepcopy(observed)
                if violation:
                    self._reset_suspicions()
                    self._suspicions = min(self._suspicions + 1, 2**63 - 1)
                    self._last_suspicion, self._last_suspicion_mono = self.clock().wall, self.clock().mono
                    monitor['targets'] = [t for t in monitor['targets'] if t not in matched]
                    self._intent = deepcopy(observed)
                    self._reconciled = dict(self._reconciled or {}, violation='suspected late-write violation')
                    if self._last_recovery is not None:
                        self._last_recovery = dict(self._last_recovery, violation='suspected late-write violation')
                    self._foreign_end()
                    kinds = {'bulk'} if any('pixels' in t for t in matched) else {'power', 'effect'}
                    self._start_quarantine(dict(components=[], kinds=kinds, cancelled=False))
                    # The suspicion starts a NEW window, never the old close.
                    self._relax_after = self.clock().mono + self._suspicion_window()
                    event = dict(code='nanoleaf-suspected-late-write', light=self.config.light,
                                 k=self._suspicions, epoch=self._epoch.number)
                    self._recovery_events = (self._recovery_events + [event])[-32:]
                else:
                    if self._effects:
                        self._effects = self._current(self._effects, effect, self.clock())
            if violation:
                try:
                    self._recovery_sink(deepcopy(event))
                except Exception:
                    pass
            # Persist incident consumption and the transition baseline, so
            # reconstruction cannot mistake an unchanged state for a new one.
            self._persist()
        except AdapterError as error:
            with self._lock:
                if current() and error.word != 'deadline-exceeded':
                    if surface == 'health':
                        if not isinstance(error, _DeferredRequest):
                            self.invalidate()
                            self._obs = replace(self._obs, direct_health=None)
                        self._obs = replace(self._obs, checked_at=public_time(self.clock().wall))
                    elif surface == 'current' and self._effects:
                        self._effects = replace(self._effects, failed=True)
        except Exception:
            pass  # no partial evidence, unsafe callback or raw data qualifies

    def _foreign_end(self):
        if self._run_brightness is not None:
            generation = self._generation
            end = dict(at=public_time(self.clock().wall), reason='foreign', look='none')
            def finish():
                try:
                    self._end_playback(generation, end)
                except Exception:
                    pass
            self._lock.defer(finish)
        self._ownership_lost = True
        self.invalidate()

    def _commit_health(self, state, now):
        if self._run_brightness is not None and (state[0] is not True or state[1] != self._run_brightness):
            self._foreign_end()
        self._state, self._state_observed = state[:2], now
        self._obs = replace(self._obs, direct_paired=True, direct_health=now.mono,
                            checked_at=public_time(now.wall), supported=True)

    def _commit_effect_ownership(self, effect):
        if (self._run_brightness is not None and self._run_effect is not None
                and valid_text(effect, byte_limit=96) and effect != self._run_effect
                and (not effect.startswith('*') or effect == '*Solid*')):
            # Reserved temporary-display markers, including *Dynamic*, have no
            # reviewed firmware ownership meaning. Keep them unknown and poll
            # again; a known native effect or solid takeover is still foreign.
            self._foreign_end()

    def refresh(self, surface, *, context=None):
        """Scheduler poll; local refusal/throttle preserves the committed cache.

        Local scheduling refusals preserve observations. Actual failures affect
        their own surface; definitive unavailability cancels local output at once.
        Quarantine recovery uses a separate epoch and complete ordered evidence.
        """
        try:
            self._check_context(context)
        except AdapterError as error:
            return self._result('not-sent', error=error.word)
        if surface not in ("health", "layout", "effect-list", "current"):
            return self._result('not-sent', error='bad-request')
        if self.config.listed_only and not self._passive:
            return self._result('not-sent', error='listed-only')
        current, deadline = self._fence(context), context.deadline
        if not current():
            return self._result('not-sent', error='deadline-exceeded')
        try:
            self._load_authority(current, deadline)
            if self._credential is None:
                return self._result('not-sent', error='not-paired')
            if surface != "health" and not self._obs.direct_paired:
                return self._result('not-sent', error='not-paired')
            resource = {"health": "/state", "layout": "/panelLayout",
                        "effect-list": "/effects", "current": "/effects/select"}[surface]
            value = self._request("GET", resource, credential=self._credential,
                                  deadline=deadline, current=current,
                                  started=lambda: self._attempted.update({surface: self.clock().mono}))
            now = self.clock()
            now = Moment(public_time(now.wall), now.mono)
            if surface == "health":
                state = self._validate_state(value)
                with self._lock:
                    self._accept(current, deadline)
                    self._commit_health(state, now)
            elif surface == "layout":
                if not isinstance(value, dict):
                    raise _InvalidLayout()
                geometry, path, safe = panel_layout(value.get("layout"), value.get("globalOrientation"))
                cache = LayoutCache(geometry, path, now)
                require_fits(cache.read(now).envelope(self.config.light))
                with self._lock:
                    self._accept(current, deadline)
                    if self._layout and self._layout.read(now).revision != cache.read(now).revision:
                        self.invalidate()
                    self._layout, self._layout_reason = cache, None
                    emitting = frozenset(panel["id"] for panel in geometry["panels"] if panel["renderable"])
                    self._spatial_safe = (safe and self._verified_canvas and emitting == self._reviewed
                                          and all(p["shape"] in ("square", "accessory") for p in geometry["panels"]))
            elif surface == "effect-list":
                if not isinstance(value, dict) or "effectsList" not in value or "select" not in value:
                    raise AdapterError("bad-request")
                candidate, selectors = self._list(value["effectsList"], now)
                candidate = self._current(candidate, value["select"], now)
                # Publish only a completely bounded list/current pair.
                with self._lock:
                    self._accept(current, deadline)
                    self._commit_effect_ownership(value['select'])
                    self._effects, self._effects_reason, self._selectors = candidate, None, selectors
            else:
                candidate = self._current(self._effects, value, now) if self._effects is not None else None
                with self._lock:
                    self._accept(current, deadline)
                    self._commit_effect_ownership(value)
                    if candidate is not None:
                        self._effects = candidate
        except _InvalidLayout:
            with self._lock:
                if current():
                    self.invalidate()
                    self._layout, self._layout_reason, self._spatial_safe = None, "invalid-layout", False
            return self._result('not-sent', error='bad-request')
        except AdapterError as error:
            with self._lock:
                if not current():
                    return self._result('not-sent', error=error.word)
                if error.word == "deadline-exceeded":
                    return self._result('not-sent', error=error.word)
                if isinstance(error, _DeferredRequest):
                    if surface == "health":
                        self._obs = replace(self._obs, checked_at=public_time(self.clock().wall))
                    elif surface == "layout" and self._layout:
                        self._layout = replace(self._layout, failed=True)
                    elif self._effects:
                        self._effects = replace(self._effects, failed=True)
                    return self._result('not-sent', error=error.word)
                if surface == "health":
                    self.invalidate()
                    self._obs = replace(self._obs, direct_health=None, checked_at=public_time(self.clock().wall),
                                        supported=False if error.word == "unsupported" else self._obs.supported)
                elif error.word in ("size-limit", "bad-request"):
                    if surface == "layout":
                        self.invalidate()
                        self._layout, self._spatial_safe = None, False
                        self._layout_reason = "size-limit" if error.word == "size-limit" else "invalid-layout"
                    else:
                        self._effects, self._effects_reason, self._selectors = None, "size-limit", {}
                elif surface == "layout" and self._layout:
                    self._layout = replace(self._layout, failed=True)
                elif self._effects:
                    self._effects = replace(self._effects, failed=True)
            return self._result('not-sent', error=error.word)
        except Exception:
            return self._result('not-sent', error='internal')
        return self._result()

    def tick(self):
        """Scheduler-safe entry: journal failures quarantine without escaping."""
        try:
            self._tick()
        except AdapterError:
            pass  # persistence has already failed closed; retry the next tick

    def _tick(self):
        """External scheduler drives this while stopped/offline as well as running.

        Routine polls have a five-second floor. Deadlines/backoff remain shared;
        explicit refresh is reserved for invalidation and deterministic fixtures.
        """
        self._drain()
        if self._draining is None and not self._lane._lock.locked():
            self._flush_retirements()
        if self._obs.closing:
            return
        # Button jobs have their own FIRST-202 deadline and two-second poll
        # floor. They must progress while ordinary authenticated reads cannot.
        self.pairing_tick()
        if self._job is not None:
            return
        with self._lock:
            previous = self._suspicions
            self._reset_suspicions()
        if previous != self._suspicions:
            self._persist()
        self._diagnose()
        now = self.clock().mono
        if self._epoch is not None:
            if now - self._attempted.get("reconcile", float("-inf")) >= 5:
                self._attempted["reconcile"] = now
                context = DispatchContext(self.clock().mono + 3, lambda: True)
                if self._credential is None:
                    self._load_authority(self._fence(context), context.deadline)
                epoch = self._epoch
                if epoch is not None:
                    self.reconcile(epoch=epoch.number, context=context)
            return
        # With scheduler entry <=1s apart and bounded 3s I/O, leave four
        # seconds of margin inside the 10s/300s observation intervals.
        for surface, interval in (("health", 6), ("current", 6),
                                  ("layout", 296), ("effect-list", 296)):
            now = self.clock().mono
            if now - self._attempted.get(surface, float("-inf")) >= interval:
                self.refresh(surface, context=DispatchContext(self.clock().mono + 3, lambda: True))

    @staticmethod
    def _validate_state(value):
        if (not isinstance(value, dict) or not isinstance(value.get("on"), dict)
                or type(value["on"].get("value")) is not bool
                or not isinstance(value.get("brightness"), dict)
                or not _integer(value["brightness"].get("value"), 0, 100)
                or value.get("colorMode") not in ("hs", "ct", "effect")):
            raise AdapterError("bad-request")
        mode = value["colorMode"]
        colour = None
        if mode == "hs":
            if (not isinstance(value.get("hue"), dict) or not isinstance(value.get("sat"), dict)
                    or not _number(value["hue"].get("value"), 0, 360)
                    or not _number(value["sat"].get("value"), 0, 100)):
                raise AdapterError("bad-request")
            colour = (value["hue"]["value"], value["sat"]["value"])
        elif mode == "ct":
            if not isinstance(value.get("ct"), dict) or not _integer(value["ct"].get("value"), 1200, 6500):
                raise AdapterError("bad-request")
            colour = value["ct"]["value"]
        return value["on"]["value"], value["brightness"]["value"], mode, colour

    @staticmethod
    def _effect(selector):
        if not valid_text(selector, byte_limit=96):
            raise AdapterError("size-limit")
        return EffectRef("nanoleaf:" + revision(["nanoleaf", selector]), selector)

    def _list(self, value, now):
        if not isinstance(value, list) or len(value) > 512:
            raise AdapterError("size-limit")
        selectors = {}
        for selector in value:
            if isinstance(selector, str) and selector.startswith("*"):
                raise AdapterError("size-limit")  # reserved random/control selectors are never playable
            ref = self._effect(selector)
            if ref.id in selectors:  # no duplicate selectors or hash collisions
                raise AdapterError("size-limit")
            selectors[ref.id] = selector
        items = tuple(self._effect(selectors[key]) for key in sorted(selectors))
        previous = self._effects
        candidate = EffectsCache(items, previous.current if previous else (), now,
                                 previous.observed if previous else Moment(0, -31),
                                 unknown_current=previous.unknown_current if previous else True)
        require_fits(candidate.read(now).envelope(self.config.light))
        return candidate, selectors

    def _current(self, cache, value, now):
        # An unrepresentable unlisted current is unknown, not a bad catalogue.
        known = valid_text(value, byte_limit=96)
        if value in ("*Solid*", "*Static*"):
            ref = None
        elif isinstance(value, str) and value.startswith("*"):
            known, ref = False, None
        else:
            ref = self._effect(value) if known else None
        candidate = replace(cache, current=(EffectCurrent("all", ref),) if known else (),
                            observed=now, unknown_current=not known, failed=False)
        require_fits(candidate.read(now).envelope(self.config.light))
        return candidate

    def _allow(self):
        truth = self.truth()
        if truth.state != "ready":
            if truth.connection["blocked"] in ("syncing", "sync-unknown", "device-unreachable", "not-paired"):
                self.invalidate()
            raise AdapterError(truth.connection["blocked"] or "device-unreachable")
        if not self._fence()():
            raise AdapterError("deadline-exceeded")
        if not self._recoverable():
            raise AdapterError('unsupported')

    def _publish(self, samples, settings, effect=None):
        sent = dict(at=self.clock().wall, route="direct", **asdict(settings),
                    effect=asdict(effect) if effect else None, confirmation="response")
        if effect:
            sent["program"] = None
        sent = public_times(sent)
        public = [asdict(sample) for sample in samples]
        result = dict(sent=dict(sent, frame=revision(dict(sent=sent, samples=public))), samples=public)
        require_fits(dict(contract_version=3, light=self.config.light, frame=result))
        return result

    def _dispatch(self, commands, result, *, deadline, operation, current=None,
                  power_state=None, validate=lambda: None):
        current = current or self._fence()
        operation["expected"] = len(commands)
        wrote = False
        try:
            for resource, body, bulk in commands:
                self._request("PUT", resource, body=body, credential=self._credential,
                              deadline=deadline, current=current, bulk=bulk,
                              operation=operation, validate=validate)
                wrote = True
        except AdapterError:
            with self._lock:
                # A partial *definite* batch is not an uncertain command. Do
                # not publish it, invent quarantine, or cancel for a local busy
                # lane. Only an uncertain transport write quarantines above.
                if wrote:
                    self._frame = None
                self._state = self._state_observed = None
                operation["cancelled"] |= not current()
            raise
        with self._lock:
            self._accept(current, deadline)
            if power_state is not None:
                self._state, self._state_observed = power_state, self.clock()
                self._run_brightness = power_state[1] if result is not None and power_state[0] else None
                self._ownership_lost = not power_state[0]
            for resource, body, bulk in commands:
                if resource == '/effects' and not bulk:
                    self._intent.pop('pixels', None)  # a native animation has no fixed pixel target
                self._intent.update(self._target(resource, body, bulk))
                if resource == '/effects' and result is not None:
                    self._run_effect = '*Static*' if bulk else body['select']
            self._frame = deepcopy(result)
        return deepcopy(result)

    def _power_commands(self, brightness):
        if (self._run_brightness == brightness or
                self._state == (True, brightness) and self._state_observed is not None
                and 0 <= self.clock().mono - self._state_observed.mono <= 30):
            return ()
        return (("/state", dict(on=dict(value=True), brightness=dict(value=brightness)), False),)

    @_control
    def apply_colours(self, frame: ColourFrame, *, deadline, operation, intent_on=False):
        self._allow()
        if type(intent_on) is not bool:
            raise AdapterError('bad-request')
        if self._ownership_lost and not intent_on:
            raise AdapterError('deadline-exceeded')
        current = self._fence(operation['context'])
        if not isinstance(frame, ColourFrame):
            raise AdapterError("bad-request")
        frame = deepcopy(frame)
        _settings(frame.settings)
        if (not _number(frame.phase, 0, 1) or frame.phase == 1
                or not isinstance(frame.samples, tuple) or not frame.samples
                or len(frame.samples) > MAX_FRAME_SAMPLES
                or any(not isinstance(s, Sample) or not _colour(s.colour) for s in frame.samples)):
            raise AdapterError("bad-request")
        layout = self.read_layout()
        if layout.reason == "size-limit":
            raise AdapterError("layout-size-limit")
        if layout.reason == "orientation-unconfirmed":
            raise AdapterError("unsupported")
        if layout.status != "ready" or frame.layout_revision != layout.revision:
            raise AdapterError("cache-stale")
        if not self._spatial_safe:
            raise AdapterError("unsupported")
        if [s.point for s in frame.samples] != [p["id"] for p in layout.path["points"]]:
            raise AdapterError("bad-request")
        result = self._publish(frame.samples, frame.settings)
        tuples = []
        for sample in sorted(frame.samples, key=lambda s: int(s.point[6:])):
            tuples.extend((int(sample.point[6:]), 1, *colour_rgb(sample.colour), 0, 0))
        data = " ".join(str(v) for v in (len(frame.samples), *tuples))
        body = dict(write=dict(command="display", animType="static", animData=data,
                               loop=False, palette=[], colorType="HSB"))
        def validate():
            live = self.read_layout()
            if live.status != "ready" or live.revision != frame.layout_revision:
                raise AdapterError("cache-stale")
            if not self._spatial_safe:
                raise AdapterError("unsupported")
        # RGB is full scale; brightness is applied exactly once by the master.
        # Install the temporary display before turning on, avoiding a flash of
        # the previous effect. Stable frames consume only the bulk request,
        # leaving aggregate HTTP capacity for required health/current polls.
        commands = (("/effects", body, True),) + self._power_commands(frame.settings.brightness)
        return self._dispatch(commands, result, deadline=deadline, current=current,
                              operation=operation, power_state=(True, frame.settings.brightness), validate=validate)

    @_control
    def play_effect(self, effect, settings: PlaySettings, *, deadline, operation):
        self._allow()
        current = self._fence(operation['context'])
        _settings(settings)
        if self._effects_reason == "size-limit":
            raise AdapterError("unsupported")
        if not self._effects or not self._effects.list_valid(self.clock()):
            raise AdapterError("cache-stale")
        if not isinstance(effect, str) or effect not in self._selectors:
            raise AdapterError("bad-request")
        ref = next(item for item in self._effects.items if item.id == effect)
        result = self._publish((), settings, ref)
        def validate():
            if not self._effects or not self._effects.list_valid(self.clock()):
                raise AdapterError("cache-stale")
            if self._selectors.get(effect) != ref.name:
                raise AdapterError("bad-request")
        commands = self._power_commands(settings.brightness) + (("/effects", dict(select=self._selectors[effect]), False),)
        return self._dispatch(commands, result, deadline=deadline, current=current,
                              operation=operation, power_state=(True, settings.brightness), validate=validate)

    @_control
    def update_brightness(self, settings: PlaySettings, *, deadline, operation):
        self._allow()
        _settings(settings)
        if not self.capabilities().brightness or not self._frame or not self._frame["sent"]["effect"]:
            raise AdapterError("unsupported")
        ref = EffectRef(**self._frame["sent"]["effect"])
        result = self._publish((), settings, ref)
        commands = (("/state", dict(brightness=dict(value=settings.brightness)), False),)
        return self._dispatch(commands, result, deadline=deadline, current=self._fence(operation['context']),
                              operation=operation, power_state=(True, settings.brightness))

    @_control
    def set_power(self, on, *, colour=None, brightness=200, transition=2, stop=False, brightness_percent=None, deadline, operation):
        self._allow()
        if (type(on) is not bool or type(stop) is not bool or not _integer(brightness, 1, 254)
                or not _number(transition, 0, 3600) or colour is not None and not _colour(colour)):
            raise AdapterError("bad-request")
        if brightness_percent is not None and not _integer(brightness_percent, 1, 100):
            raise AdapterError("bad-request")
        if on and colour is not None:
            self._require_uniform()
        body = dict(on=dict(value=on))
        if on:
            body["brightness"] = dict(value=max(1, round(brightness / 254 * 100)) if brightness_percent is None
                                      else brightness_percent, duration=round(transition))
        # The closed Nanoleaf state surface is power/brightness only. The shared
        # colour argument is validated, but only verified bulk frames set colour.
        state = ((True, body["brightness"]["value"]) if on
                 else (False, self._state[1] if self._state else None))
        commands = (("/state", body, False),)
        if on and colour is not None:
            tuples = []
            for pid in sorted(self._reviewed):
                tuples.extend((pid, 1, *colour_rgb(colour), 0, 0))
            data = ' '.join(str(v) for v in (len(self._reviewed), *tuples))
            display = dict(write=dict(command='display', animType='static', animData=data,
                                      loop=False, palette=[], colorType='HSB'))
            commands = (('/effects', display, True),) + commands
        def validate():
            if on and colour is not None:
                self._require_uniform()
        self._dispatch(commands, None, deadline=deadline, validate=validate,
                       operation=operation, power_state=state, current=self._fence(operation['context']))

    def _uniform_ready(self, now):
        # Uniform colour needs authenticated complete membership and the exact
        # temporary display path, but no coordinate rotation or layout path.
        return (self._spatial_safe and self._layout is not None and self._layout_reason is None
                and self._layout.read(now).status == 'ready')

    def _require_uniform(self):
        if not self._spatial_safe or self._layout_reason is not None:
            raise AdapterError('unsupported')
        if self._layout is None or self._layout.read(self.clock()).status != 'ready':
            raise AdapterError('cache-stale')

    @_snapshot
    def pairing_status(self):
        return self._obs.direct_paired

    @_control
    def pairing_start(self, *, deadline, operation):
        if self.config.listed_only:
            raise AdapterError("listed-only")
        if not self._obs.supported:
            raise AdapterError("unsupported")
        if self._obs.direct_paired:
            return PairingReply(200, True)
        if not self._fence()():
            raise AdapterError("deadline-exceeded")
        if self._store is None:
            raise AdapterError("device-unreachable")
        now = self.clock().mono
        if self._job is None or now >= self._job[0]:
            self._job = (now + 30, float("-inf"), self._fence(operation["context"]))
        return PairingReply(202, False)

    def pairing_tick(self):
        """Scheduler-only, at most once/2s; owner first holds power 5–7s.

        Candidate authority is passively validated and durably stored before any
        paired observation. Raw keys never enter a public return value.
        """
        if self.config.listed_only or self._job is None:
            return
        job = self._job
        deadline, last, fence = job
        current = lambda: self._job is job and fence() and self.clock().mono < deadline
        if not current():
            self._job = None
            return
        if self.clock().mono - last < 2:
            return
        job = (deadline, self.clock().mono, fence)
        self._job = job
        minted = False
        try:
            value = self._request("POST", "/api/v1/new", deadline=min(deadline, self.clock().mono + 2.5),
                                  current=current, pairing=True)
            if (not isinstance(value, dict) or value.keys() != {"auth_token"}
                    or not isinstance(value["auth_token"], str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", value["auth_token"])):
                self._job = None
                return
            candidate = value["auth_token"].encode("ascii")
            minted = True
            state = self._request("GET", "/state", credential=candidate,
                                  deadline=min(deadline, self.clock().mono + 2.5), current=current, pairing=True)
            self._validate_state(state)
            if current() and self._store(self.config.credential_owner, candidate,
                                         deadline=deadline, is_current=current) is True and current():
                with self._lock:
                    self._accept(current, deadline)
                    self._credential, self._loaded = candidate, True
                    now = self.clock()
                    self._state = (state["on"]["value"], state["brightness"]["value"])
                    self._state_observed = now
                    self._obs = replace(self._obs, direct_paired=True, direct_health=now.mono,
                                        checked_at=public_time(now.wall))
            self._job = None
        except _LocalSkip:
            # Retry a busy/backed-off lane only before minting authority;
            # a skipped candidate validation must not mint another token.
            if minted:
                self._job = None
        except AdapterError as error:
            if minted or error.word not in ("not-paired", "device-unreachable") or self.clock().mono >= deadline:
                self._job = None
        except Exception:
            self._job = None  # never render raw storage failures
        if self._job is job:
            # Space actual POST attempts, including time spent waiting for the
            # shared lane or a reply; scheduler entry times are insufficient.
            self._job = (deadline, self.clock().mono, fence)
