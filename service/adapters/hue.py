"""Guarded CLIP v2 adapter; inert construction, private bindings, no discovery.

Scheduler calls refresh()/bridge.poll_pairing()/bridge.pump_events(); readers
never perform I/O. Share ONE HueBridge per physical bridge, including areas.
The OpenSSL 3 codec is provisioned only on Start from private custody.
Release closes DTLS locally and never sends CLIP Stop. Streaming stays gated
until the operator records commissioning evidence and explicitly enables it.
"""

from copy import deepcopy
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from decimal import Decimal, ROUND_HALF_EVEN
from functools import wraps
import colorsys
import fcntl
import http.client
import json
import ipaddress
import logging
import math
import os
import re
import socket
import ssl
import stat
import struct
import threading
import time
import weakref
from urllib.parse import urlsplit

from .base import (
    Adapter, AdapterConfig, AdapterError, AdapterSnapshot, ColourFrame, DispatchContext,
    DispatchRecord, DispatchResult, Effects, GUARD_VALID_SECONDS,
    Layout, LayoutCache, MAX_FRAME_SAMPLES, MAX_RAW_BYTES, Moment, PairingReply,
    PlaySettings, QuarantineState, ReconciliationSnapshot, RouteObservation, Sample, Support, canonical_bytes,
    capabilities, check_private_json_depth, connection_truth, fresh, public_time, public_times, require_fits, revision, valid_text,
)


def system_clock():
    return Moment(time.time(), time.monotonic())


# Public trust anchors, never credentials. Vendor source:
# https://developers.meethue.com/develop/application-design-guidance/using-https/
# Public mirror: https://github.com/openhue/openhue-go/blob/main/certs.go
# The legacy Philips and current Signify roots both remain necessary.
HUE_ROOT_CA_PEM = """-----BEGIN CERTIFICATE-----
MIICMjCCAdigAwIBAgIUO7FSLbaxikuXAljzVaurLXWmFw4wCgYIKoZIzj0EAwIw
OTELMAkGA1UEBhMCTkwxFDASBgNVBAoMC1BoaWxpcHMgSHVlMRQwEgYDVQQDDAty
b290LWJyaWRnZTAiGA8yMDE3MDEwMTAwMDAwMFoYDzIwMzgwMTE5MDMxNDA3WjA5
MQswCQYDVQQGEwJOTDEUMBIGA1UECgwLUGhpbGlwcyBIdWUxFDASBgNVBAMMC3Jv
b3QtYnJpZGdlMFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEjNw2tx2AplOf9x86
aTdvEcL1FU65QDxziKvBpW9XXSIcibAeQiKxegpq8Exbr9v6LBnYbna2VcaK0G22
jOKkTqOBuTCBtjAPBgNVHRMBAf8EBTADAQH/MA4GA1UdDwEB/wQEAwIBhjAdBgNV
HQ4EFgQUZ2ONTFrDT6o8ItRnKfqWKnHFGmQwdAYDVR0jBG0wa4AUZ2ONTFrDT6o8
ItRnKfqWKnHFGmShPaQ7MDkxCzAJBgNVBAYTAk5MMRQwEgYDVQQKDAtQaGlsaXBz
IEh1ZTEUMBIGA1UEAwwLcm9vdC1icmlkZ2WCFDuxUi22sYpLlwJY81Wrqy11phcO
MAoGCCqGSM49BAMCA0gAMEUCIEBYYEOsa07TH7E5MJnGw557lVkORgit2Rm1h3B2
sFgDAiEA1Fj/C3AN5psFMjo0//mrQebo0eKd3aWRx+pQY08mk48=
-----END CERTIFICATE-----
-----BEGIN CERTIFICATE-----
MIIBzDCCAXOgAwIBAgICEAAwCgYIKoZIzj0EAwIwPDELMAkGA1UEBhMCTkwxFDAS
BgNVBAoMC1NpZ25pZnkgSHVlMRcwFQYDVQQDDA5IdWUgUm9vdCBDQSAwMTAgFw0y
NTAyMjUwMDAwMDBaGA8yMDUwMTIzMTIzNTk1OVowPDELMAkGA1UEBhMCTkwxFDAS
BgNVBAoMC1NpZ25pZnkgSHVlMRcwFQYDVQQDDA5IdWUgUm9vdCBDQSAwMTBZMBMG
ByqGSM49AgEGCCqGSM49AwEHA0IABFfOO0jfSAUXGQ9kjEDzyBrcMQ3ItyA5krE+
cyvb1Y3xFti7KlAad8UOnAx0FBLn7HZrlmIwm1QnX0fK3LPM13mjYzBhMB0GA1Ud
DgQWBBTF1pSpsCASX/z0VHLigxU2CAaqoTAfBgNVHSMEGDAWgBTF1pSpsCASX/z0
VHLigxU2CAaqoTAPBgNVHRMBAf8EBTADAQH/MA4GA1UdDwEB/wQEAwIBBjAKBggq
hkjOPQQDAgNHADBEAiAk7duT+IHbOGO4UUuGLAEpyYejGZK9Z7V9oSfnvuQ5BQIg
IYSgwwxHXm73/JgcU9lAM6c8Bmu3UE3kBIUwBs1qXFw=
-----END CERTIFICATE-----
"""


def _integer(value, low=0, high=65535):
    return type(value) is int and low <= value <= high


def _number(value, low, high):
    return type(value) in (int, float) and math.isfinite(value) and low <= value <= high


def _rounded(value):
    value = float(Decimal(str(value)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_EVEN))
    return 0 if value == 0 else value


def _colour(colour):
    return isinstance(colour, dict) and (
        colour.keys() == {"ct"} and _integer(colour["ct"], 153, 500)
        or colour.keys() == {"hue", "sat"}
        and _number(colour["hue"], 0, 359.9) and round(colour["hue"], 1) == colour["hue"]
        and _number(colour["sat"], 0, 100) and round(colour["sat"], 4) == colour["sat"])


def _settings(settings):
    if (not isinstance(settings, PlaySettings) or not isinstance(settings.program, str)
            or not re.fullmatch(r"[a-z0-9-]{1,24}", settings.program)
            or not _integer(settings.brightness, 1, 100) or not _integer(settings.round, 2, 3600)
            or not _integer(settings.offset, 0, 359) or not _integer(settings.transition, 0, 100)
            or settings.plays not in ("loop", "pingpong")
            or settings.direction not in ("forward", "reverse")):
        raise AdapterError("bad-request")


def _ref(value, kind):
    if not isinstance(value, dict) or value.get("rtype") != kind or not _rid(value.get("rid")):
        raise AdapterError("bad-request")
    return value["rid"]


def _rid(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value))


def _decode(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError()
            result[key] = value
        return result
    def constant(_):
        raise ValueError()
    try:
        if len(raw) > MAX_RAW_BYTES:
            raise ValueError()
        value = json.loads(raw, object_pairs_hook=pairs, parse_constant=constant)
        # Also rejects unpaired surrogates, including in otherwise unused fields.
        canonical_bytes(value)
        return value
    except Exception:
        raise AdapterError("device-unreachable") from None


@dataclass(frozen=True)
class ClipReply:
    status: int
    body: object = field(repr=False)
    retry_after: float | None = None


@dataclass(frozen=True)
class _DispatchAccounting:
    """Private operation/journal accounting; controllers consume DispatchResult.

    Counts include every dispatched batch component, including uncertain work.
    This is internal evidence, never a public sent-frame receipt.
    """

    outcome: str = "not-sent"
    cancelled: bool = False
    epoch: int = 0
    accepted: int = 0
    rejected: int = 0
    uncertain: int = 0
    partial: int = 0
    serial: int = 0
    end_reason: str | None = None
    components: tuple[str, ...] = ()
    generation: int | None = None


class _CommandFailure(AdapterError):
    def __init__(self, word, dispatch):
        super().__init__(word)
        self.dispatch = dispatch


def _mutation(*, passive=False):
    """Keep private transport failures and accounting inside the v2 boundary."""
    def decorate(method):
        @wraps(method)
        def call(self, *args, context=None, **kwargs):
            if not passive and self.config.listed_only:
                return self._result("not-sent", error="listed-only")
            on = args[0] if args else kwargs.get("on")
            stopping = method.__name__ == "set_power" and (kwargs.get("stop") is True or on is False)
            previous = getattr(self._calls, "active", None)
            operation = dict(context=context, dispatch=None, cancelled=stopping,
                             generation=self._generation)
            self._calls.active = operation
            try:
                if stopping:
                    stopped = self.cancel()
                    if stopped.error:
                        return stopped
                self._check_context(context)
                value = method(self, *args, context=context, **kwargs)
                self._check_context(context)
                return self._completion(operation, value=value)
            except AdapterError as error:
                if isinstance(error, _CommandFailure):
                    operation["dispatch"] = error.dispatch
                return self._completion(operation, error=error.word)
            except Exception:
                return self._completion(operation, error="internal")
            finally:
                self._calls.active = previous
        return call
    return decorate


@dataclass(frozen=True)
class _Quarantine:
    epoch: int
    binding: object = field(repr=False)
    dispatches: tuple[int, ...]
    kinds: frozenset[str]
    fields: frozenset[str]


@dataclass(frozen=True)
class _LookToken:
    epoch: int


def _write_class(reply, path):
    """CLIP v2 light PUT semantics, not generic HTTP status semantics.

    A resource acknowledgement proves acceptance. A validated CLIP error with
    no acknowledgement proves rejection only on the documented client-refusal
    statuses. Bodyless 204 is NOT a Hue light PUT acknowledgement. Other
    adapters must apply their own endpoint's semantics (204 can be valid).
    """
    if not isinstance(reply, ClipReply) or not _integer(reply.status, 100, 599):
        return "uncertain"
    body = reply.body
    try:
        if len(canonical_bytes(body)) > MAX_RAW_BYTES:
            return "uncertain"
    except Exception:
        return "uncertain"
    if (not isinstance(body, dict) or not isinstance(body.get("errors"), list)
            or not isinstance(body.get("data"), list)
            or any(not isinstance(e, dict) or not isinstance(e.get("description"), str)
                   for e in body["errors"])):
        return "uncertain"
    acknowledgement = [{"rid": path.rsplit("/", 1)[1], "rtype": "light"}]
    if 200 <= reply.status < 300 and body["data"] == acknowledgement:
        # Warnings cannot negate the explicitly acknowledged component. They
        # cannot establish acceptance of any other component either.
        return ("accepted" if all(e["description"] in _WARNING_CODES for e in body["errors"])
                else "known-partial-result")
    if reply.status in (400, 401, 403, 404, 429) and body["errors"] and body["data"] == []:
        return "definitely-rejected"
    return "uncertain"


# CLIP resource acknowledgements with these delivery warnings still acknowledge
# bridge acceptance, never physical Zigbee delivery. Published protocol example:
# https://community.openhab.org/t/problem-with-hue-switches-randomly-reporting-4xxx-action-when-pressing-any-of-the-other-buttons/149896
# Match closed, fixed strings; never put the input or an interpolated field in logs.
_WARNING_CODES = {
    f"device (light) has communication issues, command (.{field}) may not have effect": "clip-delivery-warning"
    for field in ("on.on", "dimming.brightness", "color.xy", "color_temperature.mirek", "dynamics.duration")}


def _log_warnings(errors):
    for warning in errors[:16]:
        description = warning.get("description") if isinstance(warning, dict) else None
        internal = _WARNING_CODES.get(description, "clip-warning-unknown") if isinstance(description, str) else "clip-warning-unknown"
        logging.getLogger(__name__).warning(internal)


class _DeadlineReader:
    """Absolute read deadline, including slow headers/body/chunk boundaries.

    Socket timeouts alone reset after every received byte. Use read1 and reset
    the socket timeout to the remaining window on each actual read instead.
    """

    def __init__(self, raw, sock, deadline):
        self._raw, self._sock, self._deadline = raw, sock, deadline
        self._buffer = bytearray()
        self._idle_timeout = None
        self.partial = False  # the last line read has begun, but not ended

    def stream_mode(self, idle_timeout):
        # Headers/handshake have an absolute deadline; a live SSE body has a
        # rolling idle timeout, renewed by heartbeats as well as data.
        self._deadline = math.inf
        self._idle_timeout = idle_timeout

    def _read1(self, size):
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError()
        self._sock.settimeout(min(remaining, self._idle_timeout or remaining))
        data = self._raw.read1(size)
        if time.monotonic() >= self._deadline:
            raise TimeoutError()
        return data

    def peek(self, size=1):
        if not self._buffer:
            self._buffer.extend(self._read1(max(1, size)))
        return bytes(self._buffer)

    def read1(self, size=-1):
        if time.monotonic() >= self._deadline:
            raise TimeoutError()
        size = MAX_RAW_BYTES + 1 if size < 0 else size
        if self._buffer:
            data = bytes(self._buffer[:size])
            del self._buffer[:size]
            return data
        return self._read1(size)

    def readinto(self, target):
        data = self.read(len(target))
        target[:len(data)] = data
        return len(data)

    def read(self, size):
        parts, count = [], 0
        while count < size:
            part = self.read1(size - count)
            if not part:
                break
            parts.append(part)
            count += len(part)
        return b"".join(parts)

    def readline(self, limit=-1):
        limit = MAX_RAW_BYTES + 1 if limit < 0 else limit
        result = bytearray()
        while len(result) < limit:
            byte = self.read1(1)
            result.extend(byte)
            self.partial = byte not in (b"", b"\n")
            if not byte or byte == b"\n":
                break
        return bytes(result)

    def close(self):
        self._raw.close()


def _recovery_keys(value, required, optional=()):
    """Closed private record shapes; known optional legacy fields may be absent."""
    return isinstance(value, dict) and required <= value.keys() and not value.keys() - required - set(optional)


class HueRecoveryJournal:
    """Private nonsecret recovery records, atomically durable before send.

    Construction is inert. The operator supplies an existing, owned 0700 state
    directory; no credentials, endpoint or raw reply is stored. One record is
    keyed by physical outputs, independently of area/route. Missing records are
    new outputs; corrupt/unsafe records fail closed. No old monotonic time is
    loaded: restart recovery always starts a new device-class wait.
    """

    def __init__(self, directory):
        self.directory = os.fspath(directory)
        self._locks = {}
        self._mutex = threading.Lock()
        self._rejected = set()
        self._blocked = set()

    def reject(self, key, light):
        with self._mutex:
            if key not in self._rejected:
                self._rejected.add(key)
                logging.getLogger(__name__).warning("v3-private-state-refused light=%s reason=recovery-unreadable", light)

    def rejected(self, key):
        return key in self._rejected

    def _claim(self, key, directory, outputs=()):
        if (not re.fullmatch(r"[a-f0-9]{64}", key) or len(outputs) > 256
                or any(not re.fullmatch(r"[a-f0-9]{64}", o) for o in outputs)):
            raise ValueError()
        with self._mutex:
            if key in self._locks:
                return
            held = []
            try:
                for name in sorted({key} | {"output-" + o for o in outputs}):
                    fd = os.open(name + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=directory)
                    held.append(fd)
                    info = os.fstat(fd)
                    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
                        raise ValueError()
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._locks[key] = held
            except Exception:
                for fd in held:
                    os.close(fd)
                raise

    def close(self, key):
        with self._mutex:
            for fd in self._locks.pop(key, ()):
                os.close(fd)

    @contextmanager
    def _directory(self):
        fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise ValueError()
            yield fd
        finally:
            os.close(fd)

    @staticmethod
    def _read_record(directory, name):
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
                raise ValueError()
            raw = source.read(MAX_RAW_BYTES + 1)
            check_private_json_depth(raw)
            return _decode(raw)

    def load(self, key, *, outputs=()):
        with self._directory() as directory:
            try:
                self._claim(key, directory, outputs)
            except BlockingIOError:
                # Another owner prevented reading its evidence. Releasing that
                # owner's lock alone cannot admit this process's empty ledger.
                with self._mutex:
                    self._blocked.add(key)
                raise
            if outputs:
                names = [name for name in os.listdir(directory) if re.fullmatch(r"[a-f0-9]{64}\.json", name)]
                if len(names) > 1024:
                    raise ValueError()
                for name in names:
                    if name == key + ".json":
                        continue
                    old = self._read_record(directory, name)
                    if not isinstance(old, dict) or not isinstance(old.get("outputs"), list):
                        raise ValueError()
                    if (set(outputs).intersection(old["outputs"])
                            and (old.get("pending") or old.get("quarantined") or old.get("monitors")
                                 or old.get("backoff", {}).get("k"))):
                        raise ValueError()  # regrouping cannot erase physical-output recovery
            try:
                os.stat(key + ".pending", dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise ValueError()  # a torn replacement is untrusted recovery state
            try:
                record = self._read_record(directory, key + ".json")
            except FileNotFoundError:
                record = None
            with self._mutex:
                self._blocked.discard(key)  # only a successful read admits saves
            return record

    def save(self, key, record):
        if key in self._rejected or key in self._blocked:
            raise ValueError()
        raw = canonical_bytes(record)
        if len(raw) > MAX_RAW_BYTES or not re.fullmatch(r"[a-f0-9]{64}", key):
            raise ValueError()
        with self._directory() as directory:
            self._claim(key, directory, record.get("outputs", ()))
            name = key + ".pending"
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, "wb") as target:
                    target.write(raw)
                    target.flush()
                    os.fsync(target.fileno())
                os.replace(name, key + ".json", src_dir_fd=directory, dst_dir_fd=directory)
                os.fsync(directory)
            except Exception:
                # A failed durable replacement stays fail-closed. Preserve its
                # pending file for inspection rather than silently deleting it.
                raise


@dataclass
class _Exchange:
    done: threading.Event = field(default_factory=threading.Event)
    reply: ClipReply | None = None
    error: str | None = None
    sent: bool = False
    closed: bool = False
    closed_at: float | None = None
    closed_mono: float | None = None
    send_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    cancel_send: bool = False

    def before_send(self):
        with self.send_lock:
            if self.cancel_send:
                raise AdapterError("deadline-exceeded")
            self.sent = True


class _TransportError(AdapterError):
    def __init__(self, word, exchange):
        super().__init__(word)
        self.exchange = exchange


class _EventStreamError(AdapterError):
    def __init__(self, reason):
        super().__init__("sync-unknown")
        self.reason = reason  # fixed reason / adapter word / exception class, never wire values


class _GuardEpochChanged(AdapterError):
    pass


class HueHTTPS:
    """Direct HTTPS only; verified TLS, no proxies, redirects or protocol logs.

    load_credentials() is a private configured store reader returning a mapping
    with application_key/client_key. No API accepts a credential or a path.
    The private caller may supply a bridge-specific trusted SSL context.
    Tests inject a transport instead of disabling TLS verification.
    """

    def __init__(self, endpoint="https://127.0.0.1", *, load_credentials=lambda: None,
                 bridge_id=None, bridge_mac=None, context=None):
        try:
            parsed = urlsplit(endpoint)
            if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                    or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
                raise ValueError()
            self._host, self._port = parsed.hostname, parsed.port or 443
            ipaddress.ip_address(self._host)  # no unbounded DNS lookup in a request
            if bridge_id is not None and not re.fullmatch(r"[0-9a-f]{16}", bridge_id):
                raise ValueError()
            if bridge_id is not None or bridge_mac is not None:
                if (not isinstance(bridge_mac, str)
                        or not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", bridge_mac)):
                    raise ValueError()
                compact = bridge_mac.replace(":", "")
                if bridge_id != compact[:6] + "fffe" + compact[6:]:
                    raise ValueError()
            self._bridge_id = bridge_id
            self._context = context
            if context is not None and (context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname):
                raise ValueError()
        except Exception:
            raise AdapterError("bad-request") from None
        self._load = load_credentials
        self._exchange_lock = threading.Lock()
        self._exchange = None

    def _key(self):
        try:
            value = self._load()
            if (not isinstance(value, dict) or not isinstance(value.get("application_key"), str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value["application_key"])
                    or not isinstance(value.get("client_key"), str)
                    or not re.fullmatch(r"[0-9a-fA-F]{32}", value["client_key"])):
                return None
            return value["application_key"]
        except AdapterError as error:
            if error.word == "deadline-exceeded":
                raise  # custody is busy, not evidence that authority is absent
            return None
        except Exception:
            return None

    @staticmethod
    def _allowed(method, path, body):
        root = "/clip/v2/resource/"
        if method == "GET" and path == "/auth/v1" and body is None:
            return True
        if method == "GET" and body is None and path in {
                root + kind for kind in ("light", "device", "entertainment", "entertainment_configuration")}:
            return True
        if (method == "PUT" and path.startswith(root + "light/")
                and _rid(path[len(root + "light/"):]) and isinstance(body, dict)):
            if (body.keys() - {"on", "dimming", "dynamics", "color", "color_temperature"}
                    or not isinstance(body.get("on"), dict) or body["on"].keys() != {"on"}
                    or type(body["on"]["on"]) is not bool
                    or {"color", "color_temperature"} <= body.keys()):
                return False
            if not body["on"]["on"] and body.keys() - {"on", "dynamics"}:
                return False
            for key, field_name, validate in (
                    ("dimming", "brightness", lambda v: _number(v, .0001, 100)),
                    ("dynamics", "duration", lambda v: _integer(v, 0, 3600000)),
                    ("color_temperature", "mirek", lambda v: _integer(v, 153, 500))):
                if key in body and (not isinstance(body[key], dict) or body[key].keys() != {field_name}
                                    or not validate(body[key][field_name])):
                    return False
            if "color" in body:
                colour = body["color"]
                if not isinstance(colour, dict) or colour.keys() != {"xy"}:
                    return False
                xy = colour["xy"]
                if (not isinstance(xy, dict) or xy.keys() != {"x", "y"}
                        or any(not _number(xy[k], 0, 1) for k in ("x", "y"))):
                    return False
            return True
        return (method == "POST" and path == "/api" and body == {
            "devicetype": "lightycon#local", "generateclientkey": True})

    def _connection(self, timeout):
        deadline = time.monotonic() + timeout
        if self._bridge_id is None:
            raise AdapterError("device-unreachable")
        context = self._context
        if context is None:
            # PROTOCOL_TLS_CLIENT retains chain + hostname verification. Unlike
            # create_default_context on 3.13+, it does not impose RFC5280 strict
            # extensions on the vendor's legacy CN-only bridge certificates.
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_verify_locations(cadata=HUE_ROOT_CA_PEM)
        if context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname:
            raise AdapterError("device-unreachable")
        connection = _BridgeHTTPSConnection(self._host, self._port, context=context,
                                            timeout=timeout, bridge_id=self._bridge_id,
                                            deadline=deadline)
        class Response(http.client.HTTPResponse):
            def __init__(self, sock, *args, **kwargs):
                super().__init__(sock, *args, **kwargs)
                self.fp = _DeadlineReader(self.fp, sock, getattr(connection, "_read_deadline", deadline))
                connection.response_wrapper = self
        connection.response_class = Response
        return connection

    def stream_request(self, method, path, body=None, **kwargs):
        """Private claim lane only; generic CLIP callers cannot Start/Stop."""
        return self.request(method, path, body, _stream=True, **kwargs)

    def request(self, method, path, body=None, *, timeout=2, application_key=None,
                drain_deadline=None, closed_clock=system_clock, _stream=False, send_fence=lambda: True):
        root = "/clip/v2/resource/entertainment_configuration/"
        stream_action = (_stream is True and method == "PUT" and path.startswith(root)
                         and _rid(path[len(root):]) and isinstance(body, dict)
                         and body == {"action": "start"})
        if not (self._allowed(method, path, body) or stream_action) or not _number(timeout, .000001, 3):
            raise AdapterError("unsupported")
        with self._exchange_lock:
            if self._exchange is not None and not self._exchange.done.is_set():
                raise AdapterError("deadline-exceeded")
        # A PUT worker owns the connection from first byte to reply/abort. The
        # caller returns within its request budget; no read is restarted after a
        # socket timeout (which would corrupt partial HTTP framing).
        if method == "PUT":
            with self._exchange_lock:
                if self._exchange is not None and not self._exchange.done.is_set():
                    raise AdapterError("deadline-exceeded")
                exchange = self._exchange = _Exchange()
            end = drain_deadline if drain_deadline is not None else time.monotonic() + 3 + 30
            send_deadline = time.monotonic() + timeout
            worker = threading.Thread(target=self._perform, args=(method, path, body),
                                      kwargs=dict(timeout=timeout, application_key=application_key,
                                                  exchange=exchange, drain_deadline=end,
                                                  send_deadline=send_deadline, closed_clock=closed_clock,
                                                  send_fence=send_fence), daemon=True)
            worker.start()
            if not exchange.done.wait(timeout):
                with exchange.send_lock:
                    if not exchange.sent:
                        # Fence a slow handshake/unscheduled worker atomically
                        # against its first byte, so a not-sent answer can never
                        # be followed by background transmission.
                        exchange.cancel_send = True
                        raise _TransportError("deadline-exceeded", exchange)
                raise _TransportError("ambiguous-command", exchange)
            if exchange.error:
                raise _TransportError(exchange.error, exchange)
            return exchange.reply
        exchange = _Exchange()
        self._perform(method, path, body, timeout=timeout, application_key=application_key,
                      exchange=exchange, drain_deadline=None)
        if exchange.error:
            raise AdapterError(exchange.error)
        return exchange.reply

    def _perform(self, method, path, body, *, timeout, application_key, exchange, drain_deadline,
                 send_deadline=None, closed_clock=system_clock, send_fence=lambda: True):
        connection, response, socket_guard, completed = None, None, None, False
        try:
            key = None if path == "/api" else application_key if application_key is not None else self._key()
            if path != "/api" and key is None:
                raise AdapterError("not-paired")  # local refusal, before send
            headers = {"Accept": "application/json"}
            if key is not None and path != "/api":
                headers["hue-application-key"] = key
            payload = None if body is None else canonical_bytes(body)
            if payload is not None:
                headers["Content-Type"] = "application/json"
            remaining = timeout if send_deadline is None else min(timeout, send_deadline - time.monotonic())
            if remaining <= 0:
                raise AdapterError("deadline-exceeded")
            connection = self._connection(remaining)
            def before_send():
                if send_fence() is not True:
                    raise AdapterError("sync-unknown")
                exchange.before_send()
            if isinstance(connection, _BridgeHTTPSConnection):
                connection._on_send = before_send if method == "PUT" else lambda: None
            connection.connect()  # TCP/TLS failures before send are definitive
            socket_guard = self._hold_socket(connection)
            if method == "PUT" and not isinstance(connection, _BridgeHTTPSConnection):
                before_send()  # no reviewed byte boundary on an injected connection
            try:
                connection.request(method, path, payload, headers)
            except Exception:
                if method != "PUT" or not getattr(connection, "bytes_started", False):
                    raise
                # Do not retry a partially sent request. Keep its one connection
                # readable through D: a valid bridge refusal may still arrive.
                exchange.sent = True
            # Production send() records the boundary immediately before sendall;
            # partial sendall failures may have delivered bytes. Test transports
            # without a byte boundary are conservatively considered sent.
            exchange.sent = method == "PUT" and getattr(connection, "bytes_started", True)
            if method == "PUT":
                connection._read_deadline = drain_deadline
                if getattr(connection, "sock", None) is not None:
                    connection.sock.settimeout(max(.000001, drain_deadline - time.monotonic()))
            response = connection.getresponse()
            raw = response.read(MAX_RAW_BYTES + 1)
            completed = (len(raw) <= MAX_RAW_BYTES
                         and (not isinstance(connection, _BridgeHTTPSConnection)
                              or (getattr(response, "isclosed", lambda: False)()
                                  and getattr(response, "length", None) in (None, 0))))
            retry = response.getheader("Retry-After")
            try:
                retry = float(retry)
            except (TypeError, ValueError):
                retry = None
            try:
                body = _decode(raw) if raw else None
            except AdapterError:
                body = None  # malformed application semantics remain uncertain for a write
            if path == "/auth/v1":
                identity = response.getheader("hue-application-id")
                body = {"application_id": identity} if _rid(identity) else None
            if isinstance(connection, _BridgeHTTPSConnection):
                connection._complete_response(completed)
            exchange.reply = ClipReply(response.status, body, retry)
        except AdapterError as error:
            exchange.sent |= method == "PUT" and bool(getattr(connection, "bytes_started", False))
            exchange.error = "ambiguous-command" if exchange.sent else error.word
        except Exception:
            # Never include/chains a URL, header, auth response or raw exception.
            exchange.sent |= method == "PUT" and bool(getattr(connection, "bytes_started", False))
            exchange.error = "ambiguous-command" if exchange.sent else "device-unreachable"
        finally:
            if connection is not None:
                exchange.closed = self._close_connection(connection, response, socket_guard, completed)
                exchange.closed_at = time.monotonic()
                if exchange.closed:
                    exchange.closed_mono = closed_clock().mono
            exchange.done.set()

    @staticmethod
    def _hold_socket(connection):
        opened = getattr(connection, "opened_socket", None)
        # http.client detaches Connection: close sockets before reading, and
        # HTTPResponse releases its file at the end of the body. Keep one raw
        # file reference so that neither can close the descriptor before the
        # worker selects linger. This reference never reads or writes.
        return opened.makefile("rb", buffering=0) if isinstance(opened, socket.socket) else None

    @staticmethod
    def _close_connection(connection, response, socket_guard, completed):
        verified = bool(getattr(connection, "abortive", False))
        opened = getattr(connection, "opened_socket", getattr(connection, "sock", None))
        response = response or getattr(connection, "response_wrapper", None)
        if isinstance(connection, _BridgeHTTPSConnection):
            if not completed:
                connection._request_abort()
            with connection._close_lock:
                # Abort intent is sticky. A read awakened by SHUT_RD can return
                # EOF or buffered data; neither can undo an earlier abort.
                connection._response_completed = not connection._abort_requested
                graceful = not connection._abort_requested
        else:
            graceful = completed
        try:
            if graceful and isinstance(connection, _BridgeHTTPSConnection):
                # Crash/unfinished exchanges retain linger-0. Only a fully
                # consumed HTTP response completed before abort earns a
                # graceful close.
                linger = struct.pack("ii", 0, 0)
                opened.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
                if opened.getsockopt(socket.SOL_SOCKET, socket.SO_LINGER, len(linger)) != linger:
                    raise OSError()
                if isinstance(opened, ssl.SSLSocket):
                    # Send close_notify without waiting for the peer's reply.
                    # An abort never enters the TLS shutdown path.
                    opened.setblocking(False)
                    try:
                        opened.unwrap()
                    except (ssl.SSLWantReadError, ssl.SSLWantWriteError, OSError):
                        pass
        except Exception:
            verified = False
        # Close every owner even if another wrapper fails. The raw guard is
        # last, so aborts send RST without FIN or TLS close_notify.
        for resource in (response, connection, opened, socket_guard):
            if resource is not None:
                try:
                    resource.close()
                except Exception:
                    verified = False
        try:
            return verified and opened is not None and opened.fileno() == -1
        except Exception:
            return False

    def events(self, *, timeout=2, idle_timeout=60, application_key=None):
        """Long-lived SSE connection with bounded headers and heartbeat idle time.

        A scheduler may reconnect under its own bounded schedule. No Last-Event-ID
        replay is treated as fresh authority; dispatch always rechecks by REST.
        """
        connection, response, socket_guard, completed = None, None, None, False
        reader, between = None, False  # between: the stream is open and no event has begun
        try:
            key = application_key if application_key is not None else self._key()
            if key is None:
                raise _EventStreamError("auth")
            connection = self._connection(timeout)
            connection.connect()
            socket_guard = self._hold_socket(connection)
            connection.request("GET", "/eventstream/clip/v2", headers={
                "Accept": "text/event-stream", "hue-application-key": key})
            response = connection.getresponse()
            if response.status in (401, 403):
                raise _EventStreamError("auth")
            if response.status != 200:
                raise AdapterError("device-unreachable")  # a refused open carries no event to be malformed
            if response.getheader("Content-Type", "").split(";")[0] != "text/event-stream":
                raise ValueError()
            if not _number(idle_timeout, 1, 120):
                raise ValueError()
            if isinstance(getattr(response, "fp", None), _DeadlineReader):
                reader = response.fp
                reader.stream_mode(idle_timeout)
            data, event_id, size, begun = [], None, 0, False
            while True:
                between = not begun
                if between and reader is not None:
                    response.peek(1)  # wait here for a line; a later timeout cuts it
                    between = False
                line = response.readline(MAX_RAW_BYTES + 1)
                if not line:
                    completed = getattr(response, "isclosed", lambda: False)()
                    return
                size += len(line)
                if size > MAX_RAW_BYTES:
                    raise ValueError()
                line = line.rstrip(b"\r\n")
                begun = bool(line) and (begun or not line.startswith(b":"))  # a comment is no event
                if not line:
                    payload = b"\n".join(data)
                    if payload.strip():
                        try:
                            envelope = _decode(payload)
                        except AdapterError:
                            raise _EventStreamError("events-malformed") from None
                        yield event_id, envelope
                    data, event_id, size = [], None, 0
                elif line.startswith(b"id:"):
                    event_id = line[3:].strip().decode("ascii")
                    if not event_id or len(event_id) > 256:
                        raise ValueError()
                elif line.startswith(b"data:"):
                    data.append(line[5:].lstrip(b" "))
        except _EventStreamError:
            raise
        except ValueError:
            raise _EventStreamError("events-malformed") from None
        except Exception as error:
            # Only an open stream between two events can be idle. A timeout before
            # that is a bridge that does not answer; within an event, or the HTTP
            # chunk that brings one, a change was cut off and is lost.
            idle = (between and isinstance(error, TimeoutError) and (reader is None
                    or not reader.partial and not (response.chunked and response.chunk_left)))
            reason = ("events-idle" if idle else
                      "read-failed:" + (error.word if isinstance(error, AdapterError) else type(error).__name__))
            raise _EventStreamError(reason) from None
        finally:
            if connection is not None:
                self._close_connection(connection, response, socket_guard, completed)


class _BridgeHTTPSConnection(http.client.HTTPSConnection):
    """Connect to the configured IP; authenticate the reviewed bridge identity."""

    def __init__(self, *args, bridge_id, deadline, **kwargs):
        super().__init__(*args, **kwargs)
        self._bridge_id, self._deadline = bridge_id, deadline
        self.auto_open = 0
        self.bytes_started = False
        self.abortive = False
        self.opened_socket = None
        self._close_lock = threading.Lock()
        self._abort_requested = False
        self._response_completed = False

    def _request_abort(self):
        with self._close_lock:
            if self._response_completed:
                return
            self._abort_requested = True
            if isinstance(self.opened_socket, socket.socket):
                try:
                    socket.socket.shutdown(self.opened_socket, socket.SHUT_RD)
                except OSError:
                    pass

    def _complete_response(self, completed):
        with self._close_lock:
            if self._abort_requested:
                raise TimeoutError()
            self._response_completed = completed

    def connect(self):
        # HTTPConnection.connect performs only TCP here: no proxy/tunnel exists.
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError()
        self.timeout = remaining
        http.client.HTTPConnection.connect(self)
        try:
            linger = struct.pack("ii", 1, 0)
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
            self.abortive = self.sock.getsockopt(socket.SOL_SOCKET, socket.SO_LINGER, len(linger)) == linger
            if not self.abortive:
                raise OSError()
            remaining = self._deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError()
            self.sock.settimeout(remaining)
            self.sock = self._context.wrap_socket(self.sock, server_hostname=self._bridge_id)
            self.opened_socket = self.sock
            if time.monotonic() >= self._deadline:
                raise TimeoutError()
        except Exception:
            self.close()
            raise

    def send(self, data):
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError()
        self.sock.settimeout(remaining)
        getattr(self, "_on_send", lambda: None)()
        self.bytes_started = True
        super().send(data)
        if time.monotonic() >= self._deadline:
            raise TimeoutError()


@dataclass(frozen=True)
class HueElement:
    """Reviewed private service/light/device identity and pinned public index."""
    id: int
    name: str
    kind: str
    path_role: str
    service: str = field(repr=False)
    light: str = field(repr=False)
    device: str = field(repr=False)


@dataclass(frozen=True)
class HueBinding:
    area: str = field(repr=False)
    elements: tuple[HueElement, ...]
    # Explicit native channel_id -> stable local index, never enumeration order.
    channels: tuple[tuple[int, int], ...]
    strip_order: tuple[int, ...]

    def physical(self):
        """Recovery identity: output/route mapping, independent of labels."""
        return dict(area=self.area,
            elements=[dict(id=e.id, kind=e.kind, path_role=e.path_role,
                           service=e.service, light=e.light, device=e.device) for e in self.elements],
            channels=self.channels, strip_order=self.strip_order)

    def __post_init__(self):
        if (not _rid(self.area) or not isinstance(self.elements, tuple)
                or not isinstance(self.channels, tuple) or not isinstance(self.strip_order, tuple)
                or any(not _integer(i, 0, 255) for i in self.strip_order)
                or not 1 <= len(self.elements) <= 256
                or not 1 <= len(self.channels) <= 256
                or any(not isinstance(e, HueElement) or not _integer(e.id)
                       or not valid_text(e.name, scalar_limit=32)
                       or e.kind not in ("strip-segment", "play-bar", "bulb", "spot", "other")
                       or e.path_role not in ("strip", "bottom", "outer")
                       or not all(_rid(v) for v in (e.service, e.light, e.device)) for e in self.elements)
                or len({e.id for e in self.elements}) != len(self.elements)
                or len({e.service for e in self.elements}) != len(self.elements)
                or len({e.light for e in self.elements}) != len(self.elements)
                or any(not isinstance(pair, tuple) or len(pair) != 2
                       or not all(_integer(i, 0, 255) for i in pair) for pair in self.channels)
                or len(dict(self.channels)) != len(self.channels)
                or len({local for _, local in self.channels}) != len(self.channels)
                or len(set(self.strip_order)) != len(self.strip_order)
                or len(self.strip_order) < 2
                or any(not _integer(i, 0, 255) or i not in dict(self.channels).values() for i in self.strip_order)):
            raise AdapterError("bad-request")


def _resources(reply, kind):
    if not isinstance(reply, dict) or reply.get("errors") != [] or not isinstance(reply.get("data"), list):
        raise AdapterError("device-unreachable")
    result = {}
    for item in reply["data"]:
        if (not isinstance(item, dict) or not _rid(item.get("id")) or item.get("type") != kind
                or item["id"] in result):
            raise AdapterError("device-unreachable")
        result[item["id"]] = item
    return result


def _services(area):
    channels = area.get("channels")
    if not isinstance(channels, list) or not 1 <= len(channels) <= 256:
        raise AdapterError("bad-request")
    result, ids = set(), set()
    for channel in channels:
        if (not isinstance(channel, dict) or not _integer(channel.get("channel_id"), 0, 255)
                or channel["channel_id"] in ids or not isinstance(channel.get("members"), list)
                or not channel["members"]):
            raise AdapterError("bad-request")
        ids.add(channel["channel_id"])
        for member in channel["members"]:
            if not isinstance(member, dict) or not _integer(member.get("index")):
                raise AdapterError("bad-request")
            result.add(_ref(member.get("service"), "entertainment"))
    return result


def _area_geometry(area):
    # Collection order and ownership/state fields never change geometry.
    channels = [dict(channel_id=c["channel_id"],
                     position={key: c.get("position", {}).get(key) for key in ("x", "y", "z")},
                     members=sorted((dict(service=m["service"], index=m["index"])
                                     for m in c["members"]), key=canonical_bytes))
                for c in area["channels"]]
    locations = area.get("locations", {})
    # Equalization and other rendering metadata do not change coordinates.
    services = locations.get("service_locations", []) if isinstance(locations, dict) else []
    geometry = [dict(service=s.get("service"), position=s.get("position"), positions=s.get("positions"))
                for s in services if isinstance(s, dict)]
    return canonical_bytes(dict(channels=sorted(channels, key=lambda c: c["channel_id"]),
                                locations=sorted(geometry, key=canonical_bytes)))


def tv_path(geometry):
    """Contract TV polyline, closed by virtual bottom; no angular ranking.

    This pure function can also replan validated owner coordinates in the
    layout-overlay worker; the adapter publishes device coordinates only.
    """
    # TODO: use the coordinator's shared service/layout_overlay.py planner once
    # that branch is integrated; keep these binding TV vectors until then.
    channels = geometry["channels"]
    xs, ys = [c["x"] for c in channels], [-c["z"] for c in channels]
    width, height = max(xs) - min(xs), max(ys) - min(ys)
    aspect = _rounded(width / height) if width and height else 1
    if not _number(aspect, .0001, 65535):
        raise AdapterError("bad-request")
    coords = {f"channel:{c['id']}": (
        _rounded((c["x"] - min(xs)) / width) if width else .5,
        _rounded((-c["z"] - min(ys)) / height) if height else .5) for c in channels}
    roles = {point: e["path_role"] for e in geometry["elements"] for point in e["points"]}
    order = geometry["strip_order"]
    if (len(order) < 2 or set(order) != {p for p in coords if roles[p] == "strip"}
            or len(set(order)) != len(order)):
        raise AdapterError("bad-request")
    xy = lambda p: (coords[p][0] * aspect, coords[p][1])
    vertices = [xy(p) for p in order]
    if (_rounded(vertices[0][0] - min(p[0] for p in vertices)) > .01
            or _rounded(max(p[0] for p in vertices) - vertices[-1][0]) > .01
            or vertices[0][0] >= vertices[-1][0]
            or _rounded(max(p[1] for p in vertices) - vertices[0][1]) > .01
            or _rounded(max(p[1] for p in vertices) - vertices[-1][1]) > .01
            or _rounded(abs(vertices[-1][1] - vertices[0][1])) > .01):
        raise AdapterError("bad-request")
    lengths = [math.dist(a, b) for a, b in zip(vertices, vertices[1:])]
    bottom = math.dist(vertices[-1], vertices[0])
    perimeter = sum(lengths) + bottom
    if not perimeter:
        raise AdapterError("bad-request")
    distances, cumulative = {}, 0
    for i, point in enumerate(order):
        distances[point] = cumulative
        if i < len(lengths):
            cumulative += lengths[i]

    def project(p, a, b):
        dx, dy = b[0] - a[0], b[1] - a[1]
        length2 = dx * dx + dy * dy
        t = min(1, max(0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / length2)) if length2 else 0
        return math.dist(p, (a[0] + t * dx, a[1] + t * dy)), t

    for point in coords:
        if roles[point] == "bottom":
            _, t = project(xy(point), vertices[-1], vertices[0])
            distances[point] = cumulative + t * bottom
        elif roles[point] == "outer":
            candidates, distance = [], 0
            for a, b, length in zip(vertices, vertices[1:], lengths):
                error, t = project(xy(point), a, b)
                candidates.append((error, distance + t * length))
                distance += length
            # Ties choose earliest distance around the perimeter.
            distances[point] = min(candidates)[1]
    points = [dict(id=p, x=x, y=y, position=_rounded(distances[p] / perimeter) % 1, placed="device")
              for p, (x, y) in coords.items()]
    points.sort(key=lambda p: (p["position"], int(p["id"].split(":")[1])))
    return dict(rule="tv-strip-v1", coordinate_space="normalized-device", aspect=aspect, points=points)


def build_layout(binding, area, lights, entertainment, devices):
    """Resolve every member; reject additions, omissions and ambiguous segments."""
    if _services(area) != {e.service for e in binding.elements}:
        raise AdapterError("bad-request")
    mapping = dict(binding.channels)
    if {c["channel_id"] for c in area["channels"]} != set(mapping):
        raise AdapterError("bad-request")
    by_service = {e.service: e for e in binding.elements}
    elements, segments, tables = [], [], {}
    for e in sorted(binding.elements, key=lambda e: e.id):
        light, service, device = lights.get(e.light, {}), entertainment.get(e.service, {}), devices.get(e.device, {})
        if (_ref(light.get("owner"), "device") != e.device
                or _ref(service.get("owner"), "device") != e.device or service.get("renderer") is not True
                or _ref(service.get("renderer_reference"), "light") != e.light
                or not isinstance(device.get("services"), list)
                or {("light", e.light), ("entertainment", e.service)} - {
                    (r.get("rtype"), r.get("rid")) for r in device["services"] if isinstance(r, dict)}):
            raise AdapterError("bad-request")
        table = service.get("segments", {}).get("segments")
        if table is None:
            table = [{"start": 0, "length": 1}]  # unsegmented renderer's only segment
        if not isinstance(table, list) or not 1 <= len(table) <= 256:
            raise AdapterError("bad-request")
        end = -1
        for index, segment in enumerate(table):
            if (not isinstance(segment, dict) or not _integer(segment.get("start"))
                    or not _integer(segment.get("length"), 1) or segment["start"] < end
                    or segment["start"] + segment["length"] > 65536):
                raise AdapterError("bad-request")
            end = segment["start"] + segment["length"]
            segments.append(dict(service=e.id, index=index, start=segment["start"], length=segment["length"]))
        tables[e.service] = table
        elements.append(dict(id=e.id, kind=e.kind, name=e.name, path_role=e.path_role, points=[]))
    if len(segments) > 256:
        raise AdapterError("size-limit")
    by_id, channels, used, raw_positions = {e["id"]: e for e in elements}, [], set(), []
    for channel in area["channels"]:
        local = mapping[channel["channel_id"]]
        position = channel.get("position")
        if (not isinstance(position, dict) or any(not _number(position.get(k), -65535, 65535) for k in ("x", "y", "z"))):
            raise AdapterError("bad-request")
        raw_positions.append(position)
        members, owners = [], set()
        for member in channel["members"]:
            service = _ref(member["service"], "entertainment")
            element, index = by_service[service], member["index"]
            if index >= len(tables[service]) or (service, index) in used:
                raise AdapterError("bad-request")
            used.add((service, index))
            members.append(dict(service=element.id, index=index, light=element.id))
            owners.add(element.id)
        # Public channel.element is singular; mixed-element channels are ambiguous.
        if len(owners) != 1:
            raise AdapterError("bad-request")
        element_id = next(iter(owners))
        by_id[element_id]["points"].append(f"channel:{local}")
        channels.append(dict(id=local, element=element_id, **{k: _rounded(position[k]) for k in ("x", "y", "z")},
                             members=sorted(members, key=lambda m: (m["service"], m["index"], m["light"]))))
    if any(not e["points"] for e in elements):
        raise AdapterError("bad-request")
    for e in elements:
        e["points"].sort(key=lambda p: int(p.split(":")[1]))
    for axis in ("x", "z"):
        raw_span = max(p[axis] for p in raw_positions) - min(p[axis] for p in raw_positions)
        rounded_span = max(c[axis] for c in channels) - min(c[axis] for c in channels)
        if raw_span and not rounded_span:
            raise AdapterError("bad-request")  # rounding cannot fabricate a collapsed device axis
    geometry = dict(type="hue-area", elements=elements, channels=sorted(channels, key=lambda c: c["id"]),
                    segments=segments, strip_order=[f"channel:{i}" for i in binding.strip_order])
    return geometry, tv_path(geometry)


@dataclass
class _PairJob:
    deadline: float
    next_poll: float
    saving: bool = False
    is_current: object = field(default=lambda: True, repr=False)


class HueBridge:
    """One physical controller's serialization, budgets, pairing and guard.

    Service policy (§7), capacity one, no accumulated burst:
      aggregate REST 8/s; light mutations 6/s; claim/stop 0.5/s; stream 20Hz.
    Guard reads and retries consume REST slots. Events have a separate socket.
    wait() is injected for virtual time. A scheduler must retain only its newest
    unsent curve sample; stream frames are refused, never queued or replayed.

    An injected stream must set reviewed_nonstealing/reviewed_codec True only
    after the separate review/firmware CI gate. claim_if_idle MUST reject a busy
    owner atomically, including a race after the guard read. owns() is a passive
    internal ownership proof, cancel() local-only. release_if_owned must never
    release a different owner. Production provisions its codec only on Start;
    its separate commissioning flag defaults closed. Release is local only.
    """

    REST_INTERVAL = 1 / 8
    LIGHT_INTERVAL = 1 / 6
    CLAIM_INTERVAL = 2
    STREAM_INTERVAL = .05
    _registry_lock = threading.Lock()
    _by_transport = weakref.WeakKeyDictionary()
    _by_identity = weakref.WeakValueDictionary()

    def __init__(self, transport, *, owner="reference", clock=system_clock,
                 wait=time.sleep, store=None, stream=None, recovery=None):
        # A second object would split guard/credential/rate ownership. Refuse
        # duplicate production identities (even at a different IP), plus reuse
        # of an injected transport. Registries do not keep bridges alive.
        identity = transport._bridge_id if isinstance(transport, HueHTTPS) else None
        with self._registry_lock:
            old = self._by_transport.get(transport)
            if old is not None and old() is not None or identity is not None and identity in self._by_identity:
                raise AdapterError("bad-request")
            self._by_transport[transport] = weakref.ref(self)
            if identity is not None:
                self._by_identity[identity] = self
        self._transport, self._owner = transport, owner
        self._started_at = clock().mono
        self._closed = False
        self.shutdown_errors = 0
        self._recovery = recovery
        self.clock, self._wait, self._store, self._stream = clock, wait, store, stream
        self._lock = threading.RLock()
        # Readers only need _lock. This separate, capacity-one I/O lane is
        # acquired per request, never across a multi-light operation.
        self._io_lock = threading.Lock()
        self._permit = threading.Condition()
        self._waiters = []
        self._due_current = set()
        self._draining = None
        self._next_rest = self._next_light = self._next_claim = self._next_stream = -math.inf
        self._backoff_until, self._failures = -math.inf, 0
        self._paired, self._health, self._checked = False, None, None
        self._areas, self._guard_at = {}, None
        self._guard_moment = None
        self._adapters, self._leases = [], {}
        self._job, self._last_event = None, None
        self._events_healthy = False
        self._event_reader = None
        self._guard_epoch = 0
        self._lapse_after = {}
        self._pending_observations = set()
        if self._stream is None and isinstance(transport, HueHTTPS):
            from .hue_stream import HueEntertainment
            self._stream = HueEntertainment(self, transport)  # no custody or network I/O

    def close(self):
        """Retire an idle bridge before reconfiguration, including live refs.

        No remote release is attempted. Old adapters become inert; a replacement
        cannot inherit an unverified lease or split a still-active I/O budget.
        """
        if self._closed:
            return
        if not self._io_lock.acquire(blocking=False):
            raise AdapterError("deadline-exceeded")
        error_word = "persistence-failed"
        try:
            if self._draining is not None and not self._draining[2].done.is_set():
                raise AdapterError("deadline-exceeded")
            self._cancel_all()
            for adapter in self._adapters:
                try:
                    adapter._load_recovery()
                    rejected = getattr(self._recovery, "rejected", None)
                    if (adapter._recovery_busy or adapter._recovery_unreadable
                            or callable(rejected) and rejected(adapter._recovery_key)):
                        # Preserve unread evidence, but keep the last save retry
                        # for an admitted ledger after a transient write failure.
                        continue
                    adapter._save_recovery()
                except Exception:
                    self.shutdown_errors += 1
            if self._event_reader is not None:
                try:
                    self._event_reader.close()
                except Exception:
                    self.shutdown_errors += 1
                    error_word = "deadline-exceeded"
                self._event_reader = None
            self._closed = True
            for adapter in self._adapters:
                if self._recovery is not None:
                    try:
                        self._recovery.close(adapter._recovery_key)
                    except Exception:
                        self.shutdown_errors += 1
            self._leases.clear()
            with self._registry_lock:
                self._by_transport.pop(self._transport, None)
                identity = getattr(self._transport, "_bridge_id", None)
                if identity is not None and self._by_identity.get(identity) is self:
                    self._by_identity.pop(identity, None)
        finally:
            self._io_lock.release()
        for adapter in self._adapters:
            self._notify_cancellation(adapter)
        if self.shutdown_errors:
            logging.getLogger(__name__).warning("hue-shutdown-errors count=%d", self.shutdown_errors)
            raise AdapterError(error_word)

    @property
    def stream_supported(self):
        return (self._stream is not None
                and (getattr(self._stream, "reviewed_nonstealing", False) is True
                     or getattr(self._stream, "commissioned", False) is True)
                and getattr(self._stream, "reviewed_codec", False) is True
                and getattr(self._stream, "codec_available", True) is True)

    @property
    def direct_paired(self):
        """Validated bridge authority, independent of the selected output route."""
        with self._lock:
            return bool(self._paired)

    def guard_for(self, binding, *, at=None):
        """Read-only (known, external) for a reviewed Hue binding, also in HA.

        No refresh, enrolment, claim, route selection or secret access.
        """
        if not isinstance(binding, HueBinding):
            raise AdapterError("bad-request")
        with self._lock:
            adapter = next((a for a in self._adapters if a.binding == binding), None)
            return self._binding_guard(binding, at or self.clock(), adapter)

    def refresh_guard(self):
        """Scheduler-only passive CLIP read, including HA-only installations.

        Schedule at most one second apart under the same controller budget.
        Status/guard_for never calls this; a local refusal keeps committed data.
        """
        try:
            self._read_areas(self.clock().mono + 2)
            self.finish_releases(self.clock().mono + 3)
            return True
        except AdapterError:
            return False
        finally:
            for adapter in self._adapters:
                self._notify_cancellation(adapter)

    @contextmanager
    def _lane(self, deadline, *, observation=None, mutation=False):
        # FIFO within each class. Scheduled observations have priority over
        # mutations and stay due across skips. No snapshot lock spans a wait.
        waiter = (object(), observation)
        wall_deadline = time.monotonic() + max(0, deadline - self.clock().mono)
        acquired = False
        with self._permit:
            self._waiters.append(waiter)
            self._permit.notify_all()
            try:
                while True:
                    if self._closed:
                        raise AdapterError("device-unreachable")
                    remaining = min(deadline - self.clock().mono, wall_deadline - time.monotonic())
                    if remaining <= 0:
                        if observation:
                            self._pending_observations.add(observation)
                        raise AdapterError("deadline-exceeded")
                    observations = [w for w in self._waiters if w[1]]
                    first = observations[0] if observations else self._waiters[0]
                    draining = self._draining is not None and not self._draining[2].done.is_set()
                    if first is waiter and not draining and self._io_lock.acquire(blocking=False):
                        acquired = True
                        break
                    self._permit.wait(min(.01, remaining))
            finally:
                self._waiters.remove(waiter)
        try:
            if mutation and (self._due_current or self._pending_observations):
                raise AdapterError("deadline-exceeded")
            yield
        finally:
            if acquired:
                self._io_lock.release()
            with self._permit:
                self._permit.notify_all()

    def register(self, adapter):
        if self._closed or adapter.config.credential_owner != self._owner:
            raise AdapterError("bad-request")
        outputs = {e.light for e in adapter.binding.elements}
        if any(outputs.intersection(e.light for e in other.binding.elements) for other in self._adapters):
            raise AdapterError("bad-request")
        self._adapters.append(adapter)

    def _cancel(self, adapter, *, ambiguous=False, kind="light", fields=(), queued=True, end_reason=None):
        with self._lock:
            if not adapter._cancel_pending:
                adapter._cancel_generation = adapter._generation
            adapter._generation += 1
            adapter._look_epoch += 1
            if queued:
                adapter._queue_epoch += 1
            adapter._frame = None
            adapter._needs_start = True
            adapter._ambiguous |= ambiguous
            if ambiguous:
                old = adapter._quarantine
                if kind != "light":
                    fields = set(fields) | {"color"}
                adapter._quarantine_epoch += 1
                adapter._quarantine = _Quarantine(
                    adapter._quarantine_epoch, adapter.binding,
                    tuple(sorted(set(old.dispatches if old else ()) | set(adapter._active_writes)
                                 | {int(s) for s in adapter._pending_work})),
                    frozenset((old.kinds if old else frozenset()) | {kind}),
                    frozenset((old.fields if old else frozenset()) | set(fields)))
                adapter._dispatch_records = [replace(record, epoch=adapter._quarantine_epoch)
                    if record.ordinal in adapter._quarantine.dispatches else record
                    for record in adapter._dispatch_records]
            adapter._dispatch_cancelled = True
            if end_reason is not None or not adapter._cancel_pending:
                adapter._cancel_reason = end_reason
            if self._leases.get(adapter.binding.area) is adapter:
                try:
                    self._stream.cancel(adapter.binding.area)  # LOCAL work only
                except Exception:
                    pass
        # Controller invalidation is explicit and outside our cache lock.
        # Event callers drain notifications after their bounded commit.
        adapter._cancel_pending = True

    def _notify_cancellation(self, adapter):
        with self._lock:
            pending, adapter._cancel_pending = adapter._cancel_pending, False
            outcome = adapter._dispatch_snapshot()
        if pending:
            adapter._on_cancel(outcome)

    def _cancel_all(self, *, ambiguous=False):
        for adapter in self._adapters:
            self._cancel(adapter, ambiguous=ambiguous)

    def _revoke_authority(self):
        with self._lock:
            self._paired = False
            # A fresh button job replaces revoked authority. Background reads
            # still using the old key must not cancel that independent attempt;
            # poll_pairing owns its validation, failure and absolute deadline.
            self._cancel_all()

    def _slot(self, kind, deadline):
        now = self.clock().mono
        due = max(now, self._next_rest, self._backoff_until,
                  self._next_light if kind == "light" else -math.inf,
                  self._next_claim if kind == "claim" else -math.inf)
        if due >= deadline:
            raise AdapterError("deadline-exceeded")
        if due > now:
            self._wait(due - now)
        now = self.clock().mono
        if now < due or now >= deadline:
            raise AdapterError("deadline-exceeded")
        self._next_rest = now + self.REST_INTERVAL
        if kind == "light":
            self._next_light = now + self.LIGHT_INTERVAL
        if kind == "claim":
            self._next_claim = now + self.CLAIM_INTERVAL

    def _request(self, method, path, *, body=None, deadline, kind="read", application_key=None,
                 fence=lambda: True, adapter=None, optional_identity=False):
        # /auth/v1 identity is optional guard evidence, not a CLIP authority
        # check. Its failure leaves all active owners foreign. Claims still use
        # their mandatory authenticated identity lookup and revoke on failure.
        optional_identity = optional_identity and method == "GET" and path == "/auth/v1"
        # No cache lock is held during the slot wait, network or controller fence.
        if method == "PUT":
            self._serve_current(deadline)
        observation = ("guard" if path.endswith("/entertainment_configuration") else
                       "current" if path.endswith("/light") else None) if method == "GET" else None
        with self._lane(deadline, observation=observation, mutation=method == "PUT"):
            self._slot(kind, deadline)
            if not fence():
                raise AdapterError("sync-unknown")
            dispatch = adapter._write_started(fields=body, element=path.rsplit("/", 1)[-1]) if method == "PUT" and adapter is not None else None
            try:
                if self.clock().mono >= deadline or not fence():
                    raise AdapterError("deadline-exceeded" if self.clock().mono >= deadline else "sync-unknown")
                extra = dict(drain_deadline=time.monotonic() + max(0, deadline - self.clock().mono) + 30) if (
                    method == "PUT" and isinstance(self._transport, HueHTTPS)) else {}
                if extra:
                    extra["closed_clock"] = self.clock
                    extra["send_fence"] = fence
                if dispatch is not None:
                    adapter._remember_command(dispatch, path.rsplit("/", 1)[-1], body)
                reply = self._transport.request(method, path, body,
                                                timeout=min(1 if method == "PUT" else 2, deadline - self.clock().mono),
                                                application_key=application_key, **extra)
            except Exception as error:
                # Transport reports the send boundary. Unknown third-party PUT
                # failures remain conservatively ambiguous; local AdapterErrors
                # and explicit pre-send failures are definitive.
                uncertain = (method == "PUT" and (not isinstance(error, AdapterError)
                             or error.word == "ambiguous-command"))
                exchange = getattr(error, "exchange", None)
                if dispatch is not None and exchange is not None and not exchange.done.is_set():
                    self._draining = (adapter, dispatch, exchange)
                if uncertain and adapter is not None:
                    adapter._record_write("uncertain")
                    self._cancel(adapter, ambiguous=True, fields=body.keys())
                    if exchange is not None:
                        self._draining = (adapter, dispatch, exchange)
                        adapter._exchanges[dispatch] = exchange
                        adapter._drain_until[dispatch] = deadline + 30
                    adapter._persist_uncertainty()
                elif dispatch is not None:
                    adapter._record_write("not-sent")
                    adapter._forget_command(dispatch)
                    adapter._retire(dispatch)
                word = "ambiguous-command" if uncertain else (
                    error.word if isinstance(error, AdapterError) else "device-unreachable")
                if word == "not-paired" and not optional_identity:
                    self._revoke_authority()
                raise AdapterError(word) from None
            finally:
                if dispatch is not None:
                    adapter._write_finished(dispatch)
            outcome = _write_class(reply, path) if method == "PUT" else None
            if adapter is not None and outcome is not None:
                adapter._record_write(outcome)
                if outcome == "uncertain":
                    # Preserve the dispatch in the epoch after the I/O permit
                    # completes too: remote completion still needs proof.
                    with self._lock:
                        adapter._active_writes.add(dispatch)
                    self._cancel(adapter, ambiguous=True, fields=body.keys())
                    adapter._write_finished(dispatch)
                    exchange = getattr(self._transport, "_exchange", None)
                    if exchange is not None:
                        adapter._exchanges[dispatch] = exchange
                        adapter._drain_until[dispatch] = deadline + 30
                    adapter._persist_uncertainty()
                else:
                    if outcome == "definitely-rejected":
                        adapter._forget_command(dispatch)
                    adapter._retire(dispatch, accepted=outcome == "accepted")
            if not isinstance(reply, ClipReply) or not _integer(reply.status, 100, 599):
                raise AdapterError("ambiguous-command" if method == "PUT" else "device-unreachable")
            if reply.status in (401, 403):
                if not optional_identity:
                    self._revoke_authority()
                raise AdapterError("not-paired")
            if reply.status == 429:
                retry = reply.retry_after
                delay = retry if _number(retry, 0, 60) else (1, 2, 4, 8, 16, 30)[min(self._failures, 5)]
                self._failures += 1
                self._backoff_until = self.clock().mono + delay
                if outcome == "uncertain":
                    raise AdapterError("ambiguous-command")
                raise AdapterError("deadline-exceeded")
            if outcome == "uncertain":
                raise AdapterError("ambiguous-command")
            if outcome == "definitely-rejected":
                raise AdapterError("device-unreachable")
            if outcome == "known-partial-result":
                _log_warnings(reply.body["errors"])
                raise AdapterError("device-unreachable")
            if not 200 <= reply.status < 300:
                raise AdapterError("device-unreachable")  # definite answer, no quarantine
            try:
                if len(canonical_bytes(reply.body)) > MAX_RAW_BYTES:
                    raise ValueError()
            except Exception:
                raise AdapterError("device-unreachable") from None
            # A complete HTTP reply resolves the write even if a callback became
            # obsolete. Cancel only its area; never fabricate uncertainty.
            if self.clock().mono >= deadline or not fence():
                if method == "PUT" and adapter is not None:
                    self._cancel(adapter, queued=False)
                raise AdapterError("deadline-exceeded" if self.clock().mono >= deadline else "sync-unknown")
            self._failures = 0
            if observation:
                with self._lock:
                    self._pending_observations.discard(observation)
            return reply.body

    def _serve_current(self, deadline):
        # If a scheduler tick was skipped, spend the next eligible slot on the
        # due observation. A fresh light is not made unreachable by a pending
        # flag, nor must a caller fail merely because its tick lost a permit.
        if self._due_current or "current" in self._pending_observations:
            observer = next(iter(self._due_current), self._adapters[0] if self._adapters else None)
            if observer is not None:
                observer._observe_lights(deadline, tickets={}, renew_health=True)

    def _read(self, kind, deadline, **kwargs):
        return _resources(self._request("GET", "/clip/v2/resource/" + kind,
                                        deadline=deadline, **kwargs), kind)

    def _guard(self, adapter, at):
        """Pure guard projection; foreign known activity outranks stale authority."""
        with self._lock:
            return self._binding_guard(adapter.binding, at, adapter)

    def _binding_guard(self, binding, at, adapter=None):
        selected = self._areas.get(binding.area)
        if selected is None:
            return False, bool(adapter and adapter._busy)
        try:
            expected = {e.service for e in binding.elements}
            if (_services(selected) != expected
                    or {c["channel_id"] for c in selected["channels"]} != set(dict(binding.channels))):
                return False, False
            known = fresh(self._guard_at, at.mono, GUARD_VALID_SECONDS)
            external = bool(adapter and adapter._busy)
            for identity, area in self._areas.items():
                if not expected.intersection(_services(area)):
                    continue
                status, streamer = area.get("status"), area.get("active_streamer")
                if status not in ("active", "inactive") or status == "inactive" and streamer is not None:
                    known = False
                elif status == "active":
                    own = (self._stream is not None and (
                        getattr(self._stream, "own_identity", lambda s: False)(streamer)
                        or adapter is not None and identity == binding.area and self._leases.get(identity) is adapter
                        and self.stream_supported and self._stream.owns(identity, streamer)))
                    external |= not own
            return known, external
        except Exception:
            return False, False

    def _read_areas(self, deadline, *, fence=lambda: True, with_epoch=False):
        # SSE loss or another complete observation can supersede an in-flight
        # reply. Discard it and try one NEW collection read in the ORIGINAL
        # budget. Never reuse that reply or override a cancelled command fence.
        cancelled = False
        def watched():
            nonlocal cancelled
            current = fence()
            cancelled = not current
            return current
        for attempt in range(2):
            try:
                return self._read_areas_once(deadline, fence=watched, with_epoch=with_epoch)
            except _GuardEpochChanged:
                current = fence()
                self._warn_lapse("epoch-changed" if current else "fence-cancelled")
                if attempt or not current:
                    raise AdapterError("sync-unknown") from None
            except AdapterError as error:
                reason = ("auth" if error.word == "not-paired" else
                          "fence-cancelled" if cancelled else
                          "read-failed:" + error.word)
                self._warn_lapse(reason)
                raise

    def _read_areas_once(self, deadline, *, fence, with_epoch):
        if getattr(self._stream, "expire", None) is not None:
            self._stream.expire()  # the release bound also runs through read failures
        epoch = [None]
        def capture():
            if epoch[0] is None:
                epoch[0] = self._guard_epoch
            return fence()
        try:
            areas = self._read("entertainment_configuration", deadline, fence=capture)
            # A collection read finds overlapping configurations without guessing IDs.
            for area in areas.values():
                _services(area)
            observed_at = self.clock()
        except AdapterError as error:
            if error.word in ("device-unreachable", "bad-request", "not-paired"):
                with self._lock:
                    self._guard_at = None
                    self._guard_epoch += 1
                    self._cancel_all()
            raise
        if (self.stream_supported and getattr(self._stream, "identify", None) is not None
                and self._stream._identity is None
                and any(a.get("status") == "active" for a in areas.values())):
            try:
                self._stream.identify(deadline, fence=fence)
            except AdapterError:
                pass  # unknown identity: every active streamer remains foreign
        if not fence():
            raise AdapterError("deadline-exceeded")
        with self._lock:
            if epoch[0] != self._guard_epoch:
                raise _GuardEpochChanged("sync-unknown")
            self._guard_epoch += 1
            self._guard_moment = observed_at
            self._areas, self._guard_at = areas, self._guard_moment.mono
            if getattr(self._stream, "observe", None) is not None:
                self._stream.observe(areas, complete=True)
            self._paired = True  # complete authenticated CLIP observation
            for adapter in self._adapters:
                adapter._busy = False  # only a complete authoritative observation clears busy evidence
                area = areas.get(adapter.binding.area)
                if self._leases.get(adapter.binding.area) is adapter:
                    try:
                        still_owned = (area is not None and area.get("status") == "active"
                                       and self._stream.owns(adapter.binding.area, area.get("active_streamer")))
                    except Exception:
                        still_owned = False
                    if not still_owned:
                        self._cancel(adapter)
                        self._leases.pop(adapter.binding.area, None)
                known, external = self._guard(adapter, self.clock())
                if not known or external:
                    self._cancel(adapter)
                if area is not None and adapter._membership is not None:
                    if adapter._membership != adapter._member_signature(area):
                        adapter._layout_invalid = True
                        adapter._topology_epoch += 1
                        self._cancel(adapter)
            return (areas, self._guard_epoch) if with_epoch else areas

    def finish_releases(self, deadline):
        if getattr(self._stream, "flush_looks", None) is not None:
            self._stream.flush_looks(deadline)

    def authoritative(self, adapter, deadline, token):
        start = self.clock().mono
        remaining = adapter._guard_remaining if adapter._guard_remaining is not None else 2
        if adapter._guard_deadline is None:
            adapter._guard_deadline = min(deadline, start + 2)
        try:
            self._read_areas(min(deadline, adapter._guard_deadline, start + remaining),
                             fence=lambda: adapter._current(token))
        except AdapterError as error:
            if error.word in ("not-paired", "deadline-exceeded") or self.clock().mono >= deadline:
                if error.word != "not-paired":
                    raise AdapterError("deadline-exceeded") from None
                raise
            raise AdapterError("sync-unknown") from None
        finally:
            if adapter._guard_remaining is not None:
                adapter._guard_remaining = max(0, remaining - (self.clock().mono - start))
        known, external = self._guard(adapter, self.clock())
        with self._lock:
            adapter._resolve_mode_echo()
        if external:
            raise AdapterError("syncing")
        if not known or not adapter._current(token):
            raise AdapterError("sync-unknown")

    def _warn_lapse(self, reason, *, recovered=False):
        # One value-free diagnostic per reason/minute, shared by bridge jobs.
        # A recovered lapse is information and has its own minute: it must
        # never hold back the warning for a real loss.
        try:
            with self._lock:
                now = self.clock().mono
                if now < self._lapse_after.get((reason, recovered), -math.inf):
                    return
                self._lapse_after[reason, recovered] = now + 60
            logger = logging.getLogger(__name__)
            if recovered:
                logger.info("hue-guard-lapse reason=%s recovered", reason)
            else:
                logger.warning("hue-guard-lapse reason=%s", reason)
        except Exception:
            pass  # diagnostics must not interrupt cancellation or guard recovery

    def event_lost(self, *, reason="events-stale"):
        """Invalidate the guard; True if that stopped a run or command of ours."""
        with self._lock:
            interrupted = any(self._leases.get(adapter.binding.area) is adapter
                              or adapter._control_lock.locked() for adapter in self._adapters)
            self._events_healthy = False
            self._guard_at = None
            self._last_event = None
            self._guard_epoch += 1
            self._cancel_all()
        # Local cancellation never releases the remote lease. Its existence is
        # not permission to resume after a reconnect or a fresh guard read.
        # Under the lock nothing is logged or notified: ingest_event, the only
        # such caller, does both after releasing it.
        if not self._lock._is_owned():
            if reason != "events-idle":  # pump_events logs it with its outcome
                self._warn_lapse(reason)
            for adapter in self._adapters:
                self._notify_cancellation(adapter)
        return interrupted

    def ingest_event(self, event_id, envelope):
        """Locally filter bridge-wide SSE before touching a logical light.

        SSE IDs are opaque, not a made-up numeric sequence. Duplicate/replayed
        IDs fail closed. Discontinuity/EOF invalidates the guard; a serialized
        collection read is required before dispatch, even with healthy events.
        """
        lapses = []
        def lose(reason):
            # Invalidate immediately under the RLock; log after releasing it.
            lapses.append(reason)
            self.event_lost(reason=reason)
        try:
            with self._lock:
                if (not isinstance(event_id, str) or not event_id or len(event_id) > 256
                        or not isinstance(envelope, list)):
                    lose("events-malformed")
                    return
                if event_id == self._last_event:
                    lose("events-replayed")
                    return
                self._last_event = event_id
                try:
                    if len(canonical_bytes(envelope)) > MAX_RAW_BYTES:
                        raise ValueError()
                    for event in envelope:
                        if not isinstance(event, dict) or not isinstance(event.get("data"), list):
                            raise ValueError()
                        for update in event["data"]:
                            if not isinstance(update, dict):
                                raise ValueError()
                            identity, kind = update.get("id"), update.get("type")
                            if kind == "entertainment_configuration":
                                if identity not in self._areas:
                                    # A new area may overlap. Never enroll it or assume it is safe.
                                    lose("area-unknown")
                                    continue
                                self._guard_epoch += 1
                                old = self._areas[identity]
                                relevant = [a for a in self._adapters if
                                            {e.service for e in a.binding.elements}.intersection(_services(old))]
                                if event.get("type") != "update":
                                    lose("events-malformed")
                                    continue
                                self._areas[identity] = dict(old, **deepcopy(update))
                                if update.get("status") == "inactive" and "active_streamer" not in update:
                                    self._areas[identity].pop("active_streamer", None)
                                if (self._events_healthy and self._guard_at is not None
                                        and {"status", "active_streamer"}.intersection(update)
                                        and getattr(self._stream, "observe", None) is not None):
                                    self._stream.observe({identity: self._areas[identity]})
                                # Sparse events never renew complete guard freshness.
                                for adapter in relevant:
                                    if (self._leases.get(identity) is adapter
                                            and self._areas[identity].get("status") != "active"):
                                        mode = adapter._mode_command
                                        if not (mode is not None and mode["mode"] == "normal"
                                                and mode["pending"] and self.clock().mono <= mode["until"]
                                                and self._areas[identity].get("status") == "inactive"):
                                            self._cancel(adapter)
                                        self._leases.pop(identity, None)
                                    if ({"channels", "locations"}.intersection(update)
                                            and _area_geometry(old) != _area_geometry(self._areas[identity])):
                                        adapter._topology_epoch += 1
                                        adapter._layout_invalid = True
                                        self._cancel(adapter)
                                    known, external = self._guard(adapter, self.clock())
                                    if not known or external:
                                        if external and getattr(self._stream, "drop_look", None) is not None:
                                            self._stream.drop_look(adapter.binding)
                                        self._cancel(adapter)
                            elif kind in ("light", "device", "entertainment"):
                                for adapter in self._adapters:
                                    allowed = {getattr(e, {"light": "light", "device": "device",
                                                          "entertainment": "service"}[kind]) for e in adapter.binding.elements}
                                    if identity in allowed:
                                        echo = event.get("type") == "update" and adapter._own_echo(kind, update)
                                        if not echo:
                                            self._cancel(adapter)
                                        topology = bool({"owner", "services", "segments", "renderer",
                                                         "renderer_reference", "channels", "locations"}.intersection(update))
                                        gradient = update.get("gradient")
                                        topology |= isinstance(gradient, dict) and bool(
                                            {"points_capable", "pixel_count"}.intersection(gradient))
                                        topology = topology and adapter._topology_changed(kind, update)
                                        if topology:
                                            adapter._layout_invalid = True
                                            adapter._topology_epoch += 1
                    if self._last_event == event_id:
                        self._events_healthy = True
                except Exception:
                    lose("events-malformed")
        finally:
            for reason in lapses:
                self._warn_lapse(reason)
            for adapter in self._adapters:
                self._notify_cancellation(adapter)

    def pump_events(self, *, limit=64):
        """Scheduler-owned long-lived reader; keep the socket between batches.

        Run on the dedicated event worker. Heartbeat idle timeout belongs to the
        transport. EOF/errors cancel local work and request a fresh REST read.
        Playback requires a new explicitly accepted Start after recovery.
        """
        if self._closed:
            raise AdapterError("device-unreachable")
        if not _integer(limit, 1, 65535):
            raise AdapterError("bad-request")
        try:
            if self._event_reader is None:
                options = {}
                if isinstance(self._transport, HueHTTPS):
                    # Serialize only the key read, never the long-lived SSE
                    # socket. A busy durable save/lane is a reconnect retry,
                    # not event loss or evidence of revoked authority.
                    try:
                        with self._lane(self.clock().mono + 2):
                            key = self._transport._key()
                    except AdapterError as error:
                        if error.word in ("device-unreachable", "deadline-exceeded"):
                            return
                        raise
                    if key is None:
                        raise AdapterError("not-paired")
                    options["application_key"] = key
                self._event_reader = iter(self._transport.events(timeout=2, **options))
            for _ in range(limit):
                event_id, envelope = next(self._event_reader)
                self.ingest_event(event_id, envelope)
            if self._guard_at is None:
                try:
                    self._read_areas(self.clock().mono + 2)
                except AdapterError:
                    pass
            return
        except Exception as error:
            reader, self._event_reader = self._event_reader, None
            try:
                if hasattr(reader, "close"):
                    reader.close()
            except Exception:
                pass  # cleanup errors must not defeat guard reconciliation
            reason = (error.reason if isinstance(error, _EventStreamError) else
                      "events-eof" if isinstance(error, StopIteration) else
                      "events-idle" if isinstance(error, TimeoutError) else
                      "auth" if isinstance(error, AdapterError) and error.word == "not-paired" else
                      "read-failed:" + (error.word if isinstance(error, AdapterError) else type(error).__name__))
            interrupted = self.event_lost(reason=reason)
        # A quiet bridge ends its stream like this about every two minutes. That
        # is information only if nothing was lost: no output of ours stopped, the
        # bridge answers now, and nobody else controls one of our areas.
        recovered = False
        try:
            self._read_areas(self.clock().mono + 2)
            recovered = not interrupted and all(self._guard(adapter, self.clock()) == (True, False)
                                                for adapter in self._adapters)
        except AdapterError:
            pass  # scheduler retries under the shared budgets, no cancel/replay
        finally:
            if reason == "events-idle":
                self._warn_lapse(reason, recovered=recovered)
            for adapter in self._adapters:
                self._notify_cancellation(adapter)

    def pairing_start(self, *, context=None):
        if self._closed:
            raise AdapterError("device-unreachable")
        with self._lock:
            if self._paired:
                return PairingReply(200, True)
            now = self.clock().mono
            if context is not None and (now >= context.deadline or context.is_current() is not True):
                raise AdapterError("deadline-exceeded")
            if self._job is not None and now < self._job.deadline:
                return PairingReply(202, False)
            if max(self._next_rest, self._backoff_until) >= (context.deadline if context else now + 3):
                raise AdapterError("device-unreachable")
            self._job = _PairJob(now + 30, now, is_current=context.is_current if context else lambda: True)
            return PairingReply(202, False)

    def poll_pairing(self):
        """Scheduler-only, <=one POST/2s, FIRST-202 absolute 30s fence."""
        with self._lock:
            job = self._job
            if job is None:
                return False
            current = lambda: self._job is job and self.clock().mono < job.deadline and job.is_current() is True
            if not current():
                self._job = None
                return False
            if job.saving or self.clock().mono < job.next_poll:
                return False
            job.next_poll = self.clock().mono + 2
            job.saving = True
        try:
            network_deadline = min(job.deadline, self.clock().mono + 2.5)
            reply = self._request("POST", "/api", body={"devicetype": "lightycon#local", "generateclientkey": True},
                                  deadline=network_deadline, fence=current)
            if not isinstance(reply, list) or len(reply) != 1 or not isinstance(reply[0], dict):
                raise ValueError()
            if reply[0].get("error", {}).get("type") == 101:
                # The link button is not pressed yet; no key was minted.
                job.next_poll = max(job.next_poll, self.clock().mono + 2)
                job.saving = False
                return False
            success = reply[0].get("success", {})
            app, client = success.get("username"), success.get("clientkey")
            if (not isinstance(app, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", app)
                    or not isinstance(client, str) or not re.fullmatch(r"[0-9a-fA-F]{32}", client)):
                raise ValueError()
            self._read("light", network_deadline, application_key=app, fence=current)
            material = canonical_bytes(dict(application_key=app, client_key=client))
            if not current() or self._store is None:
                raise ValueError()
            job.saving = True
        except Exception:
            if self._job is job:
                self._job = None
            return False
        # Durable storage is outside the bridge lock. Passive readers and safety
        # processing remain available throughout a slow private fsync callback.
        try:
            saved = self._store(self._owner, material, deadline=job.deadline, is_current=current)
        except Exception:
            saved = False  # never render any storage/credential exception
        with self._lock:
            if saved is True and current():
                self._paired = True
                self._job = None
                return True
            if self._job is job:
                self._job = None
            return False


def _xy(colour):
    # Inherited xy-srgb-d65-v1 conversion. Brightness is independent.
    if "ct" in colour:
        temperature = 1000000 / colour["ct"]
        if temperature <= 4000:
            x = -.2661239e9 / temperature ** 3 - .2343580e6 / temperature ** 2 + .8776956e3 / temperature + .179910
        else:
            x = -3.0258469e9 / temperature ** 3 + 2.1070379e6 / temperature ** 2 + .2226347e3 / temperature + .240390
        if temperature <= 2222:
            y = -1.1063814 * x ** 3 - 1.34811020 * x ** 2 + 2.18555832 * x - .20219683
        elif temperature <= 4000:
            y = -.9549476 * x ** 3 - 1.37418593 * x ** 2 + 2.09137015 * x - .16748867
        else:
            y = 3.0817580 * x ** 3 - 5.87338670 * x ** 2 + 3.75112997 * x - .37001483
        return dict(x=_rounded(x), y=_rounded(y))
    rgb = colorsys.hsv_to_rgb(colour["hue"] / 360, colour["sat"] / 100, 1)
    rgb = [c / 12.92 if c <= .04045 else ((c + .055) / 1.055) ** 2.4 for c in rgb]
    xyz = [sum(a * b for a, b in zip(row, rgb)) for row in (
        (.4124564, .3575761, .1804375), (.2126729, .7151522, .0721750),
        (.0193339, .1191920, .9503041))]
    return dict(x=_rounded(xyz[0] / sum(xyz)), y=_rounded(xyz[1] / sum(xyz)))


class HueAdapter(Adapter):
    """Direct Hue implementation of base.Adapter; HA uses its separate adapter.

    Private configuration fixes every output and local index. No light name,
    product-name inference, discovery response or event can enroll an output.
    is_current is the controller's route/generation fence; cancellation is also
    enforced internally for guard loss, layout changes and uncertain writes.
    """

    RELAXATION_WINDOW = 5

    def __init__(self, config: AdapterConfig, *, bridge: HueBridge, binding: HueBinding,
                 is_current=lambda: True, is_binding_current=lambda: True,
                 on_cancel=lambda outcome: None):
        if config.adapter != "hue" or config.mode != "direct":
            raise AdapterError("unsupported")
        self.config, self.bridge, self.binding = config, bridge, binding
        self.clock, self._is_current = bridge.clock, is_current
        self._is_binding_current, self._on_cancel = is_binding_current, on_cancel
        self._layout, self._frame, self._membership = None, None, None
        self._layout_reason = "device-unreachable"
        self._layout_invalid = self._ambiguous = self._busy = False
        self._support = Support(False, False, False, False)
        self._light_features = {}
        self._generation = 0
        self._look_epoch = 0
        self._topology_epoch = 0
        self._control_lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._observed_state = None
        self._topology_fields = {}
        self._ct_bounds, self._brightness_min = {}, {}
        self._quarantine, self._quarantine_epoch = None, 0
        self._write_serial, self._active_writes = 0, set()
        self._accepted = self._rejected = self._uncertain = self._partial = 0
        self._dispatch_cancelled = self._cancel_pending = False
        self._cancel_reason = None
        self._cancel_generation = None
        self._dispatch_complete = False
        self._guard_remaining = None
        self._guard_deadline = None
        self._calls = threading.local()
        self._components = []
        self._expected_writes = 0
        self._dispatch_records = []
        self._reconciliation = None
        self._health = None
        self._control_ticket = 0
        self._pending_looks = 0
        self._queue_epoch = 0
        self._needs_start = False
        self._ownership_baseline = None
        self._recovery_loaded = False
        self._saved_recovery = None
        self._saved_journal = None
        self._recovery_bad = False
        self._recovery_busy = False
        self._recovery_unreadable = False
        self._suspicion_k = 0
        self._last_suspicion_wall = self._last_suspicion_mono = None
        self._backoff_started = None
        self._pending_work = {}
        self._exchanges = {}
        self._drain_until = {}
        self._settled_at = {}
        self._monitors = []
        self._recovery_record = None
        self._late_results = []
        self._processed_exchanges = set()
        self._journal_lock = threading.RLock()
        self._commands = []
        self._mode_command = None
        self._recovery_key = revision(sorted(e.light for e in binding.elements))
        self._output_keys = sorted(revision(e.light) for e in binding.elements)
        bridge.register(self)

    @property
    def recovery_record(self):
        """Bounded value-free diagnostic, never a physical delivery receipt."""
        with self.bridge._lock:
            return deepcopy(self._recovery_record)

    @property
    def late_results(self):
        with self.bridge._lock:
            return tuple(self._late_results)

    def _load_recovery(self):
        if self._recovery_loaded:
            return
        with self._journal_lock:
            if self._recovery_loaded:
                return
            if self.bridge._recovery is None:
                self._recovery_loaded = True
                return
            try:
                record = self.bridge._recovery.load(self._recovery_key, outputs=self._output_keys)
                if record is None:
                    return
                if (not _recovery_keys(record, {"version", "binding", "outputs", "epoch", "serial", "pending", "monitors"},
                                       {"quarantined", "backoff", "diagnostic"})
                        or record.get("version") != 1
                        or record.get("binding") not in (revision(self.binding.physical()),
                                                        revision(asdict(self.binding)))
                        or record.get("outputs") != self._output_keys
                        or not _integer(record.get("epoch"), 0, 2**63 - 1)
                        or not _integer(record.get("serial"), 0, 2**63 - 1)
                        or not isinstance(record.get("pending"), dict)
                        or len(record["pending"]) > 256
                        or not isinstance(record.get("monitors"), list) or len(record["monitors"]) > 16):
                    raise ValueError()
                saved = canonical_bytes(record)
                pending = record["pending"]
                for serial, work in pending.items():
                    if (not serial.isdecimal() or not 1 <= int(serial) <= record["serial"]
                            or not _recovery_keys(work, {"kind", "fields"}, {"element", "closed", "suspected"})
                            or work.get("kind") not in ("light", "claim", "release", "stream")
                            or not isinstance(work.get("fields"), dict)
                            or type(work.get("suspected", False)) is not bool
                            or work.get("element") not in {e.light for e in self.binding.elements} | {None}):
                        raise ValueError()
                    if work["kind"] == "light" and not HueHTTPS._allowed(
                            "PUT", "/clip/v2/resource/light/" + (work["element"] or ""), work["fields"]):
                        raise ValueError()
                    if work["kind"] != "light" and work["fields"]:
                        raise ValueError()  # known non-light records have no field payload
                    if work.get("closed") is True or isinstance(self.bridge._transport, HueHTTPS):
                        # The journal's exclusive lifetime output locks prove
                        # the previous owner is gone. Production sockets had
                        # SO_LINGER(1,0) before sending; process exit closed them,
                        # including Start requests and local DTLS sessions.
                        # Startup begins a fresh S, never device-state clearance.
                        self._settled_at[int(serial)] = self.bridge._started_at
                        work["closed"] = True
                self._quarantine_epoch, self._write_serial = record["epoch"], record["serial"]
                self._pending_work = pending
                backoff = record.get("backoff", dict(k=0, last_suspicion=None))
                if (not _recovery_keys(backoff, {"k", "last_suspicion"})
                        or not _integer(backoff.get("k"), 0, 2**63 - 1)
                        or (backoff["k"] == 0 and backoff.get("last_suspicion") is not None)
                        or (backoff["k"] > 0 and not _number(backoff.get("last_suspicion"), 0, 253402300800))):
                    raise ValueError()
                self._suspicion_k, self._last_suspicion_wall = backoff["k"], backoff["last_suspicion"]
                if self._suspicion_k:
                    # A saved wall timestamp cannot prove elapsed time across
                    # clock adjustments. Start a fresh monotonic origin, retain
                    # the incident count/time, and conservatively wait again.
                    self._last_suspicion_mono = self.clock().mono
                    self._backoff_started = self.clock().mono
                # No previous process's monotonic clock is ever reused.
                self._monitors = record["monitors"]
                for monitor in self._monitors:
                    work = monitor.get("work", {}) if isinstance(monitor, dict) else {}
                    current = monitor.get("current") if isinstance(monitor, dict) else None
                    if (not _recovery_keys(monitor, {"work", "dispatch", "current"}, {"baseline", "suspected"})
                            or not _recovery_keys(work, {"kind", "fields", "element"}, {"closed", "suspected"})
                            or work.get("kind") != "light" or work.get("element") not in {e.light for e in self.binding.elements}
                            or not _integer(monitor.get("dispatch"), 1, record["serial"])
                            or not isinstance(work.get("fields"), dict) or not HueHTTPS._allowed(
                                "PUT", "/clip/v2/resource/light/" + work["element"], work["fields"])
                            or not _recovery_keys(current, {"on", "brightness"}, {"element", "ct", "xy", "colour_mode"})
                            or "xy" in current and not _recovery_keys(current["xy"], {"x", "y"})
                            or type(current.get("on")) is not bool
                            or not _number(current.get("brightness"), 0, 100)):
                        raise ValueError()
                    baseline = monitor.setdefault("baseline", deepcopy(current))
                    if (not _recovery_keys(baseline, {"on", "brightness"}, {"element", "ct", "xy", "colour_mode"})
                            or "xy" in baseline and not _recovery_keys(baseline["xy"], {"x", "y"})
                            or type(baseline.get("on")) is not bool
                            or not _number(baseline.get("brightness"), 0, 100)
                            or type(monitor.get("suspected", False)) is not bool):
                        raise ValueError()
                self._recovery_record = record.get("diagnostic")
                if self._recovery_record is not None and (not _recovery_keys(self._recovery_record,
                        {"result"}, {"epoch", "light", "k"})
                        or self._recovery_record.get("result") not in (
                            "cleared by relaxation", "cleared by proof", "suspected late-write violation")):
                    raise ValueError()
                if pending or record.get("quarantined") is True:
                    self._restore_quarantine()
                for monitor in self._monitors:
                    monitor["until"] = self.clock().mono + 600
                self._saved_recovery, self._saved_journal = saved, self.bridge._recovery
            except BlockingIOError:
                logging.getLogger(__name__).warning(
                    "v3-private-state-refused light=%s reason=recovery-busy", self.config.light)
                self._recovery_busy = True
                self._recovery_bad = True
                self._restore_quarantine()
            except Exception:
                reject = getattr(self.bridge._recovery, "reject", None)
                if callable(reject):
                    reject(self._recovery_key, self.config.light)
                self._recovery_unreadable = True
                self._recovery_bad = True
                self._restore_quarantine()
            finally:
                self._recovery_loaded = True

    def _restore_quarantine(self):
        with self.bridge._lock:
            self._quarantine_epoch += 1
            self._ambiguous = self._needs_start = True
            kinds = frozenset(w["kind"] for w in self._pending_work.values()) or frozenset({"light"})
            fields = frozenset(k for w in self._pending_work.values() for k in w["fields"])
            if kinds - {"light"}:
                fields |= {"color"}  # CLIP cannot attest streamed pixels; retain the full control row
            self._quarantine = _Quarantine(self._quarantine_epoch, self.binding,
                                           tuple(int(s) for s in self._pending_work), kinds, fields)

    def _save_recovery(self):
        if self.bridge._closed:
            return
        self._load_recovery()
        if self._recovery_busy or self._recovery_unreadable:
            raise AdapterError("persistence-failed")
        with self._journal_lock:
            if self.bridge._recovery is None:
                if isinstance(self.bridge._transport, HueHTTPS) and self._pending_work:
                    raise AdapterError("persistence-failed")
                return
            with self.bridge._lock:
                record = dict(version=1, binding=revision(self.binding.physical()), epoch=self._quarantine_epoch,
                              outputs=self._output_keys,
                              serial=self._write_serial, pending=deepcopy(self._pending_work),
                              quarantined=self._quarantine is not None,
                              backoff=dict(k=self._suspicion_k, last_suspicion=self._last_suspicion_wall),
                              diagnostic=deepcopy(self._recovery_record),
                              monitors=[{k: deepcopy(v) for k, v in m.items() if k != "until"} for m in self._monitors])
            try:
                raw = canonical_bytes(record)
                if (self._saved_journal is self.bridge._recovery and raw == self._saved_recovery
                        and not self._recovery_bad):
                    return
                self.bridge._recovery.save(self._recovery_key, record)
                self._saved_recovery, self._saved_journal = raw, self.bridge._recovery
            except Exception:
                self._recovery_bad = True
                self._restore_quarantine()
                self.bridge._cancel(self)
                raise AdapterError("persistence-failed") from None

    def _persist_uncertainty(self):
        try:
            self._save_recovery()
        except AdapterError:
            # The durable pre-send marker remains unretired. Storage failure
            # cannot replace an already uncertain device outcome with a 500.
            pass

    def _retire(self, dispatch, *, accepted=False):
        with self.bridge._lock:
            work = self._pending_work.pop(str(dispatch), None)
            self._settled_at.pop(dispatch, None)
            if accepted and work is not None:
                for monitor in self._monitors:
                    if monitor["work"]["element"] == work["element"]:
                        monitor["current"].update(self._expected(work))
        self._save_recovery()

    def _poll_recovery(self):
        self._load_recovery()
        with self.bridge._lock:
            exchanges = tuple(self._exchanges.items())
        for dispatch, exchange in exchanges:
            if not exchange.done.is_set():
                continue
            with self.bridge._lock:
                if dispatch in self._settled_at or self._exchanges.get(dispatch) is not exchange:
                    continue
                element = self._pending_work.get(str(dispatch), {}).get("element") or ""
            outcome = _write_class(exchange.reply, "/clip/v2/resource/light/" + element) if exchange.reply else (
                "uncertain" if exchange.sent else "not-sent")
            with self.bridge._lock:
                if self._exchanges.get(dispatch) is not exchange:
                    continue
                if dispatch not in self._processed_exchanges:
                    self._processed_exchanges.add(dispatch)
                    self._late_results.append(_DispatchAccounting(outcome, True, self._quarantine_epoch,
                        accepted=int(outcome == "accepted"), rejected=int(outcome == "definitely-rejected"),
                        uncertain=int(outcome == "uncertain"), partial=int(outcome == "known-partial-result"), serial=dispatch))
                    self._late_results = self._late_results[-16:]
                    self._dispatch_records = [replace(record,
                        outcome="known-partial" if outcome == "known-partial-result" else outcome,
                        late_reply=exchange.reply is not None and outcome != "uncertain",
                        draining=False) if record.ordinal == dispatch else record
                        for record in self._dispatch_records]
                if exchange.closed and (outcome != "uncertain" or self.clock().mono >= self._drain_until.get(dispatch, math.inf)):
                    # A healthy late reply needn't add a scheduler polling
                    # interval to S. Incomplete replies still wait the full D.
                    self._settled_at[dispatch] = (exchange.closed_mono if outcome != "uncertain"
                        and exchange.closed_mono is not None else self.clock().mono)
                    if str(dispatch) in self._pending_work:
                        self._pending_work[str(dispatch)]["closed"] = True
                if self.bridge._draining is not None and self.bridge._draining[:2] == (self, dispatch):
                    self.bridge._draining = None
            self._save_recovery()

    def _dispatch_snapshot(self):
        complete = self._dispatch_complete or self._expected_writes > 0 and self._accepted == self._expected_writes
        outcome = ("uncertain" if self._uncertain else "known-partial-result"
                   if self._partial or self._accepted and (self._rejected or not complete) else
                   "accepted" if self._accepted else "definitely-rejected" if self._rejected else "not-sent")
        return _DispatchAccounting(outcome, self._dispatch_cancelled, self._quarantine_epoch,
                           self._accepted, self._rejected, self._uncertain, self._partial,
                           end_reason=self._cancel_reason, components=tuple(self._components),
                           generation=self._cancel_generation)

    def _record_write(self, outcome):
        with self.bridge._lock:
            self._components.append(outcome)
            self._dispatch_records.append(DispatchRecord(self._write_serial, self._quarantine_epoch,
                "known-partial" if outcome == "known-partial-result" else outcome))
            self._dispatch_records = self._dispatch_records[-32:]
            if outcome == "accepted":
                self._accepted += 1
            elif outcome == "definitely-rejected":
                self._rejected += 1
            elif outcome == "uncertain":
                self._uncertain += 1
            elif outcome == "known-partial-result":
                self._partial += 1

    def _write_started(self, *, kind="light", fields=None, element=None):
        self._load_recovery()
        with self.bridge._lock:
            self._write_serial += 1
            self._active_writes.add(self._write_serial)
            dispatch = self._write_serial
            self._pending_work[str(dispatch)] = dict(kind=kind, fields=deepcopy(fields or {}), element=element)
        try:
            # fsync is outside the snapshot lock and must precede any I/O that
            # can transmit a mutation, including claim/release/stream handoff.
            self._save_recovery()
        except AdapterError:
            self._write_finished(dispatch)
            self.bridge._cancel(self)
            raise
        return dispatch

    def _write_finished(self, dispatch):
        with self.bridge._lock:
            self._active_writes.discard(dispatch)

    def _remember_command(self, dispatch, element, fields):
        # Register immediately before transport entry, including while its reply
        # is pending. Sparse CLIP updates have no dispatch/context id: this is
        # bounded command correlation, never physical-delivery evidence.
        with self.bridge._lock:
            now = self.clock().mono
            self._commands = [c for c in self._commands if c["until"] >= now][-255:]
            self._commands.append(dict(dispatch=dispatch, element=element, fields=deepcopy(fields),
                until=now + fields.get("dynamics", {}).get("duration", 0) / 1000 + 2))

    def _forget_command(self, dispatch):
        with self.bridge._lock:
            self._commands = [c for c in self._commands if c["dispatch"] != dispatch]

    @staticmethod
    def _echo_state(update):
        # Exclude only known resource identity/metadata. Unknown fields remain
        # state and cannot silently ride along on an otherwise matching echo.
        non_state_keys = {"id", "type", "id_v1", "owner", "metadata", "service_id", "product_data"}
        capabilities = {"dimming": {"min_dim_level"}, "color": {"gamut", "gamut_type"},
                        "color_temperature": {"mirek_schema"}, "dynamics": {"status_values"},
                        "effects": {"status_values", "effect_values"},
                        "alert": {"action_values"}, "signaling": {"signal_values"},
                        "gradient": {"points_capable", "pixel_count"}}
        fields = {}
        for key, value in update.items():
            if key in non_state_keys or key == "mode":  # mode has its own ownership check
                continue
            if isinstance(value, dict):
                value = {k: v for k, v in value.items() if k not in capabilities.get(key, ())}
                if key == "effects_v2":
                    value = deepcopy(value)
                    for part in ("action", "status"):
                        if isinstance(value.get(part), dict):
                            value[part].pop("effect_values", None)
                            if not value[part]:
                                value.pop(part)
                if not value and (key in capabilities or key == "effects_v2"):
                    continue
            fields[key] = value
        return fields

    @staticmethod
    def _matches_echo(command, fields):
        # Expand only known companions, never arbitrary state from the cache or
        # the event. In particular a CT command may produce xy, and an xy command
        # leaves CT invalid; neither permits an unrelated colour/mode change.
        expected = deepcopy(command)
        ct = command.get("color_temperature", {}).get("mirek")
        if ct is not None:
            expected["color_temperature"]["mirek_valid"] = True
            expected["color"] = dict(xy=_xy(dict(ct=ct)))
        elif "color" in command:
            expected["color_temperature"] = dict(mirek=None, mirek_valid=False)
        if "dynamics" in command:
            expected["dynamics"].update(status="none", speed=0.0, speed_valid=False)
        if {"on", "dimming", "color", "color_temperature"}.intersection(command):
            expected["effects"] = dict(status="no_effect", effect="no_effect")
            expected["effects_v2"] = dict(status=dict(effect="no_effect"))

        def equal(actual, wanted, path):
            if isinstance(wanted, dict):
                if not isinstance(actual, dict):
                    return False
                if path == ("color", "xy") and actual.keys() != {"x", "y"}:
                    return False
                return all(k in wanted and equal(v, wanted[k], path + (k,)) for k, v in actual.items())
            if type(wanted) in (float, int):
                if not _number(actual, -math.inf, math.inf):
                    return False
                tolerance = .0001
                if path == ("dimming", "brightness"):
                    # The PUT uses four decimals; CLIP reports two decimals.
                    if not _number(actual, 0, 100):
                        return False
                    tolerance = .005
                elif path == ("color_temperature", "mirek"):
                    if not _integer(actual, 153, 500):
                        return False
                    tolerance = 1  # integer-mirek device quantisation
                elif path in (("color", "xy", "x"), ("color", "xy", "y")):
                    if not _number(actual, 0, 1):
                        return False
                    # Direct xy: four-decimal reports and the Zigbee grid.
                    # Derived CT xy: allow the bridge's white-point conversion
                    # to differ slightly from our Planckian approximation.
                    tolerance = .002 if ct is not None else .0001
                return abs(actual - wanted) <= tolerance + 1e-9
            return type(actual) is type(wanted) and actual == wanted

        return bool(fields) and equal(fields, expected, ())

    def _own_echo(self, kind, update):
        """Called under the cache lock; never waits or performs network I/O."""
        if kind != "light":
            return False
        if (isinstance(update.get("gradient"), dict)
                and {"points_capable", "pixel_count"}.intersection(update["gradient"])
                and self._topology_changed(kind, update)):
            return False
        if "owner" in update:
            # Owner is not command state, but must not defeat the private
            # binding/authority check when present in a real bridge echo.
            element = next(e for e in self.binding.elements if e.light == update["id"])
            if update["owner"] != dict(rtype="device", rid=element.device):
                return False
        if (getattr(self.bridge._stream, "ending_members", lambda a: False)(self.binding.area)
                and not self._topology_changed(kind, update)):
            return True  # session-ending member changes until first inactive
        fields = self._echo_state(update)
        now = self.clock().mono
        self._commands = [c for c in self._commands if c["until"] >= now]
        if "mode" in update:
            mode = update["mode"]
            command = self._mode_command
            if mode == "streaming" and self.bridge._leases.get(self.binding.area) is self:
                area = self.bridge._areas.get(self.binding.area, {})
                verified = self.bridge.stream_supported and self.bridge._stream.owns(
                    self.binding.area, area.get("active_streamer"))
            else:
                verified = (mode == "normal" and command is not None and not command["pending"]
                    and command["mode"] == mode and now <= command["until"]
                    and self.bridge._areas.get(self.binding.area, {}).get("status") == "inactive")
            if not verified:
                if (command is None or not command["pending"] or command["mode"] != mode
                        or now > command["until"]):
                    return False
                # Defer only this mode observation until the claim/release reply
                # and the operation's authoritative ownership read. Guard and
                # foreign state updates are never buffered.
                command["buffered"] = True
        if not fields:
            return True
        # Every changed field must be part of ONE still-plausible command for
        # this exact resource. Arbitrary state equality or a recent timestamp
        # alone does not classify an update as an own echo.
        return any(c["element"] == update["id"] and self._matches_echo(c["fields"], fields)
                   for c in self._commands)

    def _resolve_mode_echo(self):
        command = self._mode_command
        if command is None or command["pending"] or not command["buffered"]:
            return
        area = self.bridge._areas.get(self.binding.area, {})
        valid = (self.clock().mono <= command["until"] and (
            command["mode"] == "normal" and area.get("status") == "inactive"
            or command["mode"] == "streaming" and self.bridge._leases.get(self.binding.area) is self
            and self.bridge.stream_supported and self.bridge._stream.owns(
                self.binding.area, area.get("active_streamer"))))
        command["buffered"] = False
        if not valid:
            self.bridge._cancel(self)

    def _check_context(self, context):
        try:
            valid = (isinstance(context, DispatchContext) and callable(context.is_current)
                     and _number(context.deadline, 0, math.inf)
                     and context.is_current() is True and self.clock().mono < context.deadline)
        except Exception:
            valid = False
        if not valid:
            raise AdapterError("deadline-exceeded")

    def _context_current(self):
        operation = getattr(self._calls, "active", None)
        if operation is None:
            return True  # private bridge scheduler, not controller admission
        try:
            self._check_context(operation["context"])
            return True
        except AdapterError:
            return False

    def _result(self, outcome="accepted", **kwargs):
        with self.bridge._lock:
            return DispatchResult(outcome, quarantine_epoch=self._quarantine.epoch if self._quarantine else None,
                                  **kwargs)

    def _completion(self, operation, *, value=None, error=None):
        if isinstance(value, DispatchResult) and error is None:
            return value
        dispatch = operation["dispatch"]
        components = tuple("known-partial" if c == "known-partial-result" else c
                           for c in dispatch.components) if dispatch else ()
        outcome = ("known-partial" if dispatch.outcome == "known-partial-result" else dispatch.outcome
                   ) if dispatch else "not-sent" if error else "accepted"
        cancelled = (operation["cancelled"] or bool(dispatch and dispatch.cancelled)
                     or operation["generation"] != self._generation)
        if isinstance(value, dict):
            with self.bridge._lock:
                if operation.get("publication_generation") != self._generation or value != self._frame:
                    error, cancelled = "deadline-exceeded", True
        if operation.get("local_commit") and error is not None:
            outcome = "accepted"
        if error is not None and not self._context_current():
            error = "deadline-exceeded"
        if error is not None and dispatch:
            components += ("not-sent",) * max(0, operation.get("expected", 0) - len(components))
        if outcome == "known-partial" and components and all(c == "accepted" for c in components):
            components += ("not-sent",)
        if error in ("stale", "persistence-failed"):
            error = "deadline-exceeded" if error == "stale" else "internal"
        if outcome == "uncertain":
            known, external = self.bridge._guard(self, self.clock())
            error = "syncing" if external else "sync-unknown" if not known else "ambiguous-command"
            cancelled = True
        elif outcome == "accepted" and error is not None:
            error = "internal" if error == "internal" else "deadline-exceeded"
        if error is not None and (dispatch and dispatch.accepted or operation.get("local_commit")) and not cancelled:
            self.cancel()
            cancelled = True
        with self.bridge._lock:
            if isinstance(value, dict) and error is None and (
                    operation.get("publication_generation") != self._generation or value != self._frame):
                error, cancelled = "deadline-exceeded", True
            epoch = dispatch.epoch if dispatch and dispatch.epoch else self._quarantine.epoch if self._quarantine else None
            return DispatchResult(outcome, cancelled, epoch, error, components,
                frame=deepcopy(value) if error is None and isinstance(value, dict) else None,
                pairing=value if error is None and isinstance(value, PairingReply) else None)

    @contextmanager
    def _operation(self, deadline, *, look=False):
        self._listed()
        with self.bridge._lock:
            if not look and self._pending_looks:
                raise _CommandFailure("deadline-exceeded", _DispatchAccounting(cancelled=self._dispatch_cancelled,
                                                                     epoch=self._quarantine_epoch))
            self._control_ticket += 1
            ticket = self._control_ticket
            queue_epoch = self._queue_epoch
            if look:
                self._pending_looks += 1
        remaining = deadline - self.clock().mono
        try:
            acquired = remaining > 0 and self._control_lock.acquire(timeout=remaining)
        finally:
            if look:
                with self.bridge._lock:
                    self._pending_looks -= 1
        if not acquired or ticket != self._control_ticket or queue_epoch != self._queue_epoch:
            if acquired:
                self._control_lock.release()
            raise _CommandFailure("deadline-exceeded", _DispatchAccounting(cancelled=self._dispatch_cancelled,
                                                                 epoch=self._quarantine_epoch))
        with self.bridge._lock:
            self._accepted = self._rejected = self._uncertain = self._partial = 0
            self._components = []
            self._expected_writes = 0
            self._dispatch_cancelled = self._dispatch_complete = False
            self._cancel_reason = None
            self._guard_remaining = 2
            self._guard_deadline = None
        try:
            yield
            if self.clock().mono >= deadline:
                raise AdapterError("deadline-exceeded")
            self._dispatch_complete = True
        except AdapterError as error:
            with self.bridge._lock:
                result = self._dispatch_snapshot()
            word = error.word
            if not self._context_current():
                word = "deadline-exceeded"
            if word == "persistence-failed":
                word = "ambiguous-command" if result.uncertain else "internal"
            if word in ("ambiguous-command", "sync-unknown"):
                known, external = self.bridge._guard(self, self.clock())
                if external or not known:
                    word = "syncing" if external else "sync-unknown"
            raise _CommandFailure(word, result) from None
        finally:
            with self.bridge._lock:
                operation = getattr(self._calls, "active", None)
                if operation is not None:
                    operation["dispatch"] = self._dispatch_snapshot()
                    operation["expected"] = self._expected_writes
                self._guard_remaining = None
                self._guard_deadline = None
            self._control_lock.release()
            for adapter in self.bridge._adapters:
                self.bridge._notify_cancellation(adapter)

    @property
    def observed_state(self):
        """Detached, local-indexed actual state from the last successful read."""
        with self.bridge._lock:
            return deepcopy(self._observed_state)

    @staticmethod
    def _member_signature(area):
        return revision(sorted((c["channel_id"], sorted(
            (_ref(m["service"], "entertainment"), m["index"]) for m in c["members"]))
                               for c in area["channels"]))

    def _current(self, token):
        try:
            current = self._look_epoch == token.epoch if isinstance(token, _LookToken) else self._generation == token
            return (current and self._context_current() and self._is_current() is True
                    and self._is_binding_current() is True)
        except Exception:
            return False

    def _observation(self, at):
        known, external = self.bridge._guard(self, at)
        return RouteObservation(selected="direct", direct_paired=self.bridge._paired,
                                direct_health=self._health if self._recovery_loaded else None,
                                checked_at=self.bridge._checked,
                                guard_known=known, external_sync=external, ambiguous=self._ambiguous)

    def observe(self):
        with self.bridge._lock:
            return self._observation(self.clock())

    def guard_observation(self, *, at):
        """House preflight uses the last complete guard, never a new timestamp."""
        from ..house import GuardObservation
        with self.bridge._lock:
            if self.bridge._guard_at is None or self.bridge._guard_moment is None:
                return None
            known, external = self.bridge._guard(self, at)
            return GuardObservation(self.bridge._guard_moment, self.config.mode,
                "syncing" if external else "sync-unknown" if not known else None, ordered=known)

    def snapshot(self):
        with self.bridge._lock:
            pending = self._quarantine
            quarantine = (QuarantineState(pending.epoch, "direct",
                tuple(f"element:{e.id}" for e in self.binding.elements), pending.dispatches, pending.binding)
                if pending else None)
            records = {record.ordinal: record for record in self._dispatch_records}
            if pending:
                for ordinal in pending.dispatches:
                    records.setdefault(ordinal, DispatchRecord(ordinal, pending.epoch, "uncertain"))
                    records[ordinal] = replace(records[ordinal], epoch=pending.epoch)
            for ordinal, exchange in self._exchanges.items():
                if ordinal in records:
                    records[ordinal] = replace(records[ordinal], draining=not exchange.done.is_set())
            return deepcopy(AdapterSnapshot(self._observation(self.clock()), self._generation,
                quarantine, self._reconciliation, tuple(records.values())[-32:]))

    @property
    def verified_direct(self):
        return False  # direct-Sky display verification is not a Hue capability

    def connection_refusal(self, *, mode, fallback):
        with self.bridge._lock:
            if self.config.listed_only:
                return "listed-only"
            if mode not in ("direct", "home-assistant") or type(fallback) is not bool:
                return "bad-request"
            if mode != "direct" or fallback:
                return "ha-unbound"
            return None

    def configure_connection(self, *, mode, fallback):
        with self.bridge._lock:
            refusal = self.connection_refusal(mode=mode, fallback=fallback)
            if refusal:
                return self._result("not-sent", error=refusal)
            self.config = replace(self.config, mode=mode, fallback=fallback)
            return self._result()

    def effect_list_valid(self, *, at):
        return False

    def clear_frame(self):
        with self.bridge._lock:
            if self.config.listed_only:
                return self._result("not-sent", error="listed-only")
            self._frame = None
            return self._result()

    def cancel(self):
        if self.config.listed_only:
            return self._result("not-sent", error="listed-only")
        if getattr(self.bridge._stream, "cancel_look", None) is not None:
            self.bridge._stream.cancel_look(self.binding)
        self.bridge._cancel(self)
        try:
            self.bridge._notify_cancellation(self)
        except Exception:
            return self._result(error="internal", cancelled=True)
        return self._result(cancelled=True)

    @_mutation()
    def publish_frame(self, frame, *, context=None):
        with self.bridge._lock:
            generation, previous = self._generation, deepcopy(self._frame)
        candidate = deepcopy(frame)
        if (previous is None or not isinstance(candidate, dict) or candidate.keys() != {"sent", "samples"}
                or not isinstance(candidate["sent"], dict)):
            raise AdapterError("bad-request")
        program = candidate["sent"].get("program")
        if not isinstance(program, str) or not re.fullmatch(r"[a-z0-9-]{1,24}", program):
            raise AdapterError("bad-request")
        expected = deepcopy(previous)
        expected["sent"]["program"] = program
        sent = {key: value for key, value in expected["sent"].items() if key != "frame"}
        expected["sent"]["frame"] = revision(dict(sent=sent, samples=expected["samples"]))
        if candidate != expected:
            raise AdapterError("bad-request")
        require_fits(dict(contract_version=3, light=self.config.light, frame=candidate))
        self._check_context(context)
        with self.bridge._lock:
            if generation != self._generation or previous != self._frame:
                raise AdapterError("deadline-exceeded")
            self._frame = candidate
            self._calls.active.update(local_commit=True, publication_generation=generation)
            return deepcopy(candidate)

    def truth(self, *, at=None):
        with self.bridge._lock:
            now = at or self.clock()
            return connection_truth(self.config, self._observation(now), now)

    def capabilities(self, *, at=None):
        with self.bridge._lock:
            now = at or self.clock()
            return capabilities(self.config, self.truth(at=now),
                                replace(self._support, spatial=self._support.spatial and len(self.binding.channels) <= 20
                                        and self.bridge.stream_supported),
                                self.read_layout(at=now).status == "ready", False)

    def _record_support(self, lights, *, reconciliation=None, observation_fence=None):
        features, ct_bounds, brightness_min, states = {}, {}, {}, []
        for element in self.binding.elements:
            light = lights.get(element.light, {})
            if _ref(light.get("owner"), "device") != element.device:
                raise AdapterError("bad-request")
            on = light.get("on")
            colour = light.get("color")
            xy = colour.get("xy") if isinstance(colour, dict) else None
            ct = light.get("color_temperature")
            schema = ct.get("mirek_schema") if isinstance(ct, dict) else None
            bounds = None
            if (isinstance(schema, dict) and _integer(schema.get("mirek_minimum"), 153, 500)
                    and _integer(schema.get("mirek_maximum"), schema["mirek_minimum"], 500)):
                bounds = (schema["mirek_minimum"], schema["mirek_maximum"])
            elif schema is None and isinstance(ct, dict) and _integer(ct.get("mirek"), 153, 500):
                bounds = (153, 500)
            ct_bounds[element.light] = bounds
            minimum = light.get("dimming", {}).get("min_dim_level", 0)
            brightness_min[element.light] = minimum if _number(minimum, 0, 100) else 0
            features[element.light] = (
                isinstance(on, dict) and type(on.get("on")) is bool,
                isinstance(xy, dict) and all(_number(xy.get(k), 0, 1) for k in ("x", "y")),
                bounds is not None)
            # Keep only safe, typed actual values; no vendor identifiers/names.
            state = dict(element=element.id, on=on["on"] if features[element.light][0] else None)
            dimming = light.get("dimming", {}).get("brightness")
            if _number(dimming, 0, 100):
                state["brightness"] = dimming
            if isinstance(ct, dict) and _integer(ct.get("mirek"), 153, 500):
                state["ct"] = ct["mirek"]
            if features[element.light][1]:
                state["xy"] = {key: xy[key] for key in ("x", "y")}
            if isinstance(ct, dict) and type(ct.get("mirek_valid")) is bool:
                if ct["mirek_valid"] and "ct" in state:
                    state["colour_mode"] = "ct"
                elif not ct["mirek_valid"] and "xy" in state:
                    state["colour_mode"] = "xy"
                    if ct.get("mirek") is None:
                        state["ct"] = None  # observed XY mode, not missing CT evidence
            states.append(state)
        support = Support(all(v[0] for v in features.values()),
                          all(v[1] or v[2] for v in features.values()), False,
                          all(v[1] for v in features.values()))
        with self.bridge._lock:
            if observation_fence is not None and observation_fence != (
                    self._write_serial, self.binding, self._topology_epoch):
                return False
            self._light_features, self._support = features, support
            self._ct_bounds, self._brightness_min = ct_bounds, brightness_min
            self._observed_state = tuple(states)
            if self._frame is not None and self._ownership_baseline is not None:
                previous = {s["element"]: s for s in self._ownership_baseline}
                if any(s["on"] is False or s.get("brightness") != previous[s["element"]].get("brightness")
                       for s in states):
                    self.bridge._cancel(self)  # no compensating look or power write
            self._check_late_write(states)
            if reconciliation is not None:
                quarantine, serial, clearance, guard_epoch, *collection = reconciliation
                required = quarantine.fields
                complete = all(state["on"] is not None and "brightness" in state
                               and ("color" not in required or "xy" in state)
                               and ("color_temperature" not in required or "ct" in state)
                               for state in states)
                stream_evidence = (quarantine.kinds == frozenset({"light"}) or
                                   self.bridge._events_healthy and guard_epoch == self.bridge._guard_epoch
                                   and self.bridge._guard(self, self.clock()) == (True, False))
                stream = self.bridge._stream
                if quarantine.kinds - {"light"} and callable(getattr(stream, "reconciliation_ready", None)):
                    # The complete area collection and light observation belong
                    # to this pass. Event loss/updates in between invalidate it.
                    stream_evidence = (guard_epoch == self.bridge._guard_epoch
                        and (self.bridge._events_healthy or collection == [True])
                        and stream.reconciliation_fence(quarantine.binding,
                                                       dispatches=quarantine.dispatches) is True)
                safe = clearance == "proof" or self.bridge._guard(self, self.clock()) == (True, False)
                self._reconciliation = ReconciliationSnapshot(quarantine.epoch, self.clock(), serial,
                    dict(lights=deepcopy(states), ownership=dict(
                        guard_known=self.bridge._guard(self, self.clock())[0],
                        external_sync=self.bridge._guard(self, self.clock())[1])),
                    clearance == "proof", complete, stream_evidence, True)
                if (clearance in ("proof", "relaxation")
                        and complete and stream_evidence and safe and self._quarantine is quarantine
                        and serial == self._write_serial and not self._active_writes
                        and quarantine.binding == self.binding and not self._recovery_bad):
                    if clearance == "relaxation":
                        by_id = {e.light: e.id for e in self.binding.elements}
                        for dispatch, work in self._pending_work.items():
                            if (work["kind"] == "light" and work["element"] in by_id
                                    and not work.get("suspected")
                                    and not any(m["dispatch"] == int(dispatch) for m in self._monitors)):
                                current = next(s for s in states if s["element"] == by_id[work["element"]])
                                self._monitors.append(dict(work=deepcopy(work), dispatch=int(dispatch), current=deepcopy(current),
                                                           baseline=deepcopy(current),
                                                           until=self.clock().mono + 600))
                        self._monitors = self._monitors[-16:]
                    self._recovery_record = dict(epoch=quarantine.epoch, result=(
                        "cleared by relaxation" if clearance == "relaxation" else "cleared by proof"))
                    if quarantine.kinds - {"light"} and clearance == "relaxation":
                        logging.getLogger(__name__).warning("hue-claim-quarantine-cleared by proof")
                    logging.getLogger(__name__).warning("hue-quarantine-%s", self._recovery_record["result"])
                    self._reconciliation = replace(self._reconciliation,
                                                   cleared_by_relaxation=clearance == "relaxation")
                    self._dispatch_records = [replace(record, cleared_by_relaxation=clearance == "relaxation")
                        if record.ordinal in quarantine.dispatches else record for record in self._dispatch_records]
                    self._pending_work.clear()
                    retained = {m["dispatch"] for m in self._monitors}
                    self._exchanges.clear()
                    self._processed_exchanges.intersection_update(retained)
                    self._settled_at = {d: at for d, at in self._settled_at.items() if d in retained}
                    self._quarantine = None
                    self._ambiguous = False
            return True

    @staticmethod
    def _expected(work):
        fields = work["fields"]
        result = {}
        for key, source, field_name in (("on", "on", "on"), ("brightness", "dimming", "brightness"),
                                        ("ct", "color_temperature", "mirek"), ("xy", "color", "xy")):
            if field_name in fields.get(source, {}):
                result[key] = fields[source][field_name]
        # dynamics.duration and streamed pixels are not observable in this row.
        return result

    @staticmethod
    def _matches(state, expected):
        def equal(actual, wanted):
            if isinstance(wanted, dict):
                return isinstance(actual, dict) and all(k in actual and equal(actual[k], v) for k, v in wanted.items())
            if type(wanted) in (float, int) and type(actual) in (float, int):
                return abs(actual - wanted) <= .0001
            return type(actual) is type(wanted) and actual == wanted
        return bool(expected) and all(k in state and equal(state[k], v) for k, v in expected.items())

    def _check_late_write(self, states):
        at = self.clock()
        now = at.mono
        if self._last_suspicion_mono is not None and now - self._last_suspicion_mono >= 86400:
            self._suspicion_k = 0
            self._last_suspicion_wall = self._last_suspicion_mono = None
            self._backoff_started = None
        self._monitors = [m for m in self._monitors if now <= m["until"]]
        by_light = {e.light: e.id for e in self.binding.elements}
        incidents = []
        for monitor in self._monitors:
            work = monitor["work"]
            state = next((s for s in states if s["element"] == by_light.get(work["element"])), None)
            expected = self._expected(work)
            current = {k: v for k, v in monitor["current"].items() if k != "element"}
            if (state is None or type(state.get("on")) is not bool or "brightness" not in state
                    or any(key not in state for key in expected)):
                continue
            baseline = {k: v for k, v in monitor["baseline"].items() if k != "element"}
            if (not monitor.get("suspected") and self._matches(state, expected)
                    and not self._matches(state, current) and not self._matches(baseline, expected)):
                monitor["suspected"] = True  # each cleared command can trigger once
                incidents.append(monitor)
            # Keep observation history separate from the current local intent.
            # In particular the next recovery read of this state is no incident.
            monitor["baseline"] = deepcopy(state)
        if incidents:
            self._suspicion_k = min(self._suspicion_k + 1, 2**63 - 1)
            self._last_suspicion_wall, self._last_suspicion_mono = at.wall, now
            self._backoff_started = now
            fields = set()
            for monitor in incidents:
                work = dict(deepcopy(monitor["work"]), suspected=True)
                self._pending_work[str(monitor["dispatch"])] = work
                fields.update(work["fields"])
            self.bridge._cancel(self, ambiguous=True, fields=fields, end_reason="foreign")
            self._recovery_record = dict(epoch=self._quarantine_epoch, result="suspected late-write violation",
                                         light=self.config.light, k=self._suspicion_k)
            logging.getLogger(__name__).warning("hue-suspected-late-write light=%s k=%d", self.config.light,
                                                self._suspicion_k)

    def _relaxation_window(self):
        # Bound exponentiation as well as the window. Hue's S is five seconds;
        # keeping max(S, ...) also preserves reviewed classes with S > 600 s.
        normal = self.RELAXATION_WINDOW
        return max(normal, min(normal * 2 ** min(self._suspicion_k, 63), 600))

    def _reconciliation_tickets(self, epoch):
        tickets = {}
        # A playback generation has been cancelled. Reconciliation instead
        # uses its own immutable epoch and a separate route/binding fence.
        for adapter in (self,):
            adapter._poll_recovery()
            with self.bridge._lock:
                quarantine, serial = adapter._quarantine, adapter._write_serial
                active = bool(adapter._active_writes)
            if quarantine is None or quarantine.epoch != epoch:
                continue
            tickets[adapter] = (quarantine, serial, None)
            if active:
                continue
            try:
                barrier = getattr(self.bridge._transport, "reconciliation_fence", None)
                ordered = (barrier is not None and adapter._is_binding_current() is True
                           and barrier(quarantine.binding, dispatches=quarantine.dispatches) is True)
                relaxed = (not adapter._recovery_bad
                           and "light" in quarantine.kinds
                           and bool(quarantine.dispatches)
                           and all(d in adapter._settled_at
                                   and self.clock().mono >= adapter._settled_at[d] + adapter.RELAXATION_WINDOW
                                   for d in quarantine.dispatches)
                           and (adapter._backoff_started is None or self.clock().mono >=
                                adapter._backoff_started + adapter._relaxation_window()))
                if quarantine.kinds - {"light"}:
                    stream = self.bridge._stream
                    ready = getattr(stream, "reconciliation_ready", None)
                    if callable(ready):
                        if not ready(quarantine.binding, dispatches=quarantine.dispatches):
                            continue
                        # Claim/stream proof is completed after the fresh reads.
                        ordered = ordered or "light" not in quarantine.kinds
                    else:
                        barrier = getattr(stream, "reconciliation_fence", None)
                        ordered = ordered and barrier is not None and barrier(
                            quarantine.binding, dispatches=quarantine.dispatches) is True
                        relaxed = False  # legacy seams retain their proof-only contract
                if ordered or relaxed:
                    tickets[adapter] = (quarantine, serial, "proof" if ordered else "relaxation")
            except Exception:
                pass  # unsupported ordering evidence never turns into success
        return tickets

    def _observe_lights(self, deadline, *, tickets, renew_health=False, authoritative_epoch=None):
        with self.bridge._lock:
            observations = {a: (a._write_serial, a.binding, a._topology_epoch) for a in self.bridge._adapters}
            guard_epoch = self.bridge._guard_epoch if authoritative_epoch is None else authoritative_epoch
        lights = self.bridge._read("light", deadline, fence=self._context_current)
        # A collection read observes every configured area's actual outputs;
        # clearance requires that area's explicit matching-epoch ticket.
        for adapter in self.bridge._adapters:
            try:
                if not self._context_current():
                    raise AdapterError("deadline-exceeded")
                ticket = (*tickets[adapter], guard_epoch, authoritative_epoch is not None) if adapter in tickets else None
                if ticket is not None and adapter._is_binding_current() is not True:
                    ticket = None
                if adapter._is_binding_current() is True:
                    committed = adapter._record_support(lights, reconciliation=ticket,
                                                        observation_fence=observations[adapter])
                    if not committed and adapter is self:
                        raise AdapterError("deadline-exceeded")  # obsolete observation, skipped
                    if committed:
                        # A shared collection read may detect an incident in a
                        # different area. Persist that area's epoch too before
                        # publishing its cancellation to the controller.
                        adapter._save_recovery()
                    if committed and renew_health:
                        with self.bridge._lock:
                            adapter._health = self.clock().mono
                            self.bridge._due_current.discard(adapter)
            except AdapterError:
                if adapter is self:
                    raise
                with self.bridge._lock:
                    adapter._health = None
                    self.bridge._cancel(adapter)
        return lights

    @staticmethod
    def _topology_values(kind, resource):
        keys = {"light": {"owner"}, "device": {"services"},
                "entertainment": {"owner", "segments", "renderer", "renderer_reference"}}[kind]
        values = {key: deepcopy(resource[key]) for key in keys if key in resource}
        gradient = resource.get("gradient")
        if kind == "light" and isinstance(gradient, dict):
            for key in ("points_capable", "pixel_count"):
                if key in gradient:
                    values["gradient." + key] = gradient[key]
        if "services" in values:
            values["services"] = sorted(values["services"], key=canonical_bytes)
        return values

    def _topology_changed(self, kind, update):
        previous = self._topology_fields.get((kind, update["id"]), {})
        return any(previous.get(key) != value
                   for key, value in self._topology_values(kind, update).items())

    @_mutation(passive=True)
    def refresh(self, surface, *, context=None):
        return self._refresh(surface, context=context)

    def _refresh(self, surface, *, context, epoch=None):
        if surface not in ("health", "layout", "effect-list", "current"):
            raise AdapterError("bad-request")
        if self.bridge._closed:
            raise AdapterError("device-unreachable")
        if surface in ("current", "health"):
            self.bridge._due_current.add(self)
        if surface == "effect-list":
            return self._result()
        if not self._refresh_lock.acquire(blocking=False):
            raise AdapterError("deadline-exceeded")
        attempt = self.clock()
        deadline, topology_epoch = context.deadline, self._topology_epoch
        try:
            self._poll_recovery()
            # Light ordering and stream settlement/window gates precede BOTH
            # reads. The stream ownership proof completes against these reads.
            tickets = self._reconciliation_tickets(epoch) if epoch is not None else {}
            stream = self.bridge._stream
            if (epoch is not None and self._quarantine is not None and self._quarantine.kinds - {"light"}
                    and callable(getattr(stream, "reconciliation_ready", None))):
                # Authenticate first: the area's optional identity discovery
                # must not hide a failed auth read with a retry in this pass.
                stream.identify(deadline, fence=self._context_current, refresh=True)
            areas, guard_epoch = self.bridge._read_areas(deadline, fence=self._context_current, with_epoch=True)
            with self.bridge._lock:
                self.bridge._paired = True
            if surface in ("health", "current"):
                self._observe_lights(deadline, tickets=tickets, renew_health=True, authoritative_epoch=guard_epoch)
                self.bridge._due_current.discard(self)
                if self._is_binding_current() is not True:
                    raise AdapterError("deadline-exceeded")
                with self.bridge._lock:
                    self._health = self.bridge._health = self.clock().mono
                    self.bridge._checked = public_time(attempt.wall)
            if surface == "layout":
                area = areas.get(self.binding.area)
                if area is None:
                    raise AdapterError("bad-request")
                membership = self._member_signature(area)
                if self._membership is not None and membership != self._membership:
                    raise AdapterError("bad-request")
                lights = self._observe_lights(deadline, tickets=tickets, authoritative_epoch=guard_epoch)
                services = self.bridge._read("entertainment", deadline, fence=self._context_current)
                devices = self.bridge._read("device", deadline, fence=self._context_current)
                geometry, path = build_layout(self.binding, area, lights, services, devices)
                cache = LayoutCache(geometry, path, self.clock())
                require_fits(cache.read(self.clock()).envelope(self.config.light))
                if self._is_binding_current() is not True:
                    raise AdapterError("deadline-exceeded")
                self._check_context(context)
                with self.bridge._lock:
                    if topology_epoch != self._topology_epoch:
                        raise AdapterError("deadline-exceeded")
                    if self._layout is not None and cache.read(self.clock()).revision != self._layout.read(self.clock()).revision:
                        self.bridge._cancel(self)
                    self._layout, self._membership = cache, membership
                    self._layout_invalid, self._layout_reason = False, None
                    self._topology_fields = {
                        (kind, identity): self._topology_values(kind, resources[identity])
                        for kind, resources, attribute in (("light", lights, "light"),
                            ("device", devices, "device"), ("entertainment", services, "service"))
                        for identity in {getattr(e, attribute) for e in self.binding.elements}}
            if epoch is None:
                self.bridge.finish_releases(deadline)
        except AdapterError as error:
            with self.bridge._lock:
                # Local contention/backoff/deadline never falsifies observations.
                if error.word in ("device-unreachable", "bad-request"):
                    if surface in ("health", "current"):
                        self._health = self.bridge._health = None
                        self.bridge._checked = public_time(attempt.wall)
                        self.bridge._cancel(self)
                    if surface == "layout" and self._layout is not None:
                        self._layout = replace(self._layout, failed=True)
                if surface == "layout" and error.word in ("bad-request", "size-limit"):
                    self._layout = None
                    self._layout_invalid = True
                    self._layout_reason = "size-limit" if error.word == "size-limit" else "invalid-layout"
                    self.bridge._cancel(self)
                elif surface == "layout" and self._layout is None and error.word != "deadline-exceeded":
                    self._layout_reason = "not-paired" if error.word == "not-paired" else "device-unreachable"
            raise
        except Exception:
            with self.bridge._lock:
                self._layout, self._layout_invalid, self._layout_reason = None, True, "invalid-layout"
                self.bridge._cancel(self)
            raise AdapterError("internal") from None
        finally:
            self._refresh_lock.release()
            try:
                self._save_recovery()
            except AdapterError:
                self._ambiguous = self._recovery_bad = True
            for adapter in self.bridge._adapters:
                self.bridge._notify_cancellation(adapter)

    @_mutation()
    def reconcile(self, *, epoch, context=None):
        """Scheduler hook: run under shared budgets even while stopped/offline.

        Light ordering needs a reviewed transport fence or named relaxation.
        Claim/stream proof additionally checks settlement, time and fresh owner
        evidence; this pass never flushes deferred looks or resumes playback.
        """
        if not _integer(epoch, 1, 2**63 - 1):
            raise AdapterError("bad-request")
        with self.bridge._lock:
            pending = self._quarantine
            if pending is None or pending.epoch != epoch:
                raise AdapterError("ambiguous-command")
        original = context
        def current():
            if original.is_current() is not True:
                return False
            with self.bridge._lock:
                return (self._quarantine is pending or self._quarantine is None
                        and self._reconciliation is not None and self._reconciliation.epoch == epoch)
        context = DispatchContext(original.deadline, current)
        self._calls.active["context"] = context
        self._refresh("current", context=context, epoch=epoch)
        with self.bridge._lock:
            if self._quarantine is not None:
                return self._result("not-sent", error="ambiguous-command")
        return self._result()

    def read_layout(self, *, at=None):
        with self.bridge._lock:
            if not self.bridge._paired:
                return Layout("unavailable", reason="not-paired")
            if self._layout is None or self._layout_invalid:
                return Layout("unavailable", reason=self._layout_reason or "invalid-layout")
            return deepcopy(self._layout.read(at or self.clock()))

    def read_effects(self, *, at=None):
        return Effects("unsupported", reason="not-supported")

    def read_frame(self):
        with self.bridge._lock:
            return dict(contract_version=3, light=self.config.light, frame=deepcopy(self._frame))

    def _listed(self):
        if self.config.listed_only:
            raise AdapterError("listed-only")

    def _allow(self):
        self._listed()
        self._load_recovery()
        if self.bridge._closed:
            raise AdapterError("device-unreachable")
        now = self.clock()
        with self.bridge._lock:
            observation = self._observation(now)
            truth = connection_truth(self.config, observation, now)
        if truth.state != "ready":
            raise AdapterError(truth.connection["blocked"] or "device-unreachable")

    def _snapshot(self, samples, settings, *, reserve=False):
        sent = public_times(dict(at=253402300799.9999 if reserve else self.clock().wall,
                    route="direct", **asdict(settings), effect=None, confirmation="handoff"))
        public = [asdict(s) for s in samples]
        result = dict(sent=dict(sent, frame=revision(dict(sent=sent, samples=public))), samples=public)
        require_fits(dict(contract_version=3, light=self.config.light, frame=result))
        return result

    def _settle_stream_write(self, dispatch, kind):
        # Only uncertain local outcomes need settlement evidence. HTTPS claims
        # retain their exchange's existing closure/drain proof instead.
        with self.bridge._lock:
            if (str(dispatch) in self._pending_work and dispatch not in self._exchanges
                    and (kind in ("stream", "release")
                         or not isinstance(self.bridge._transport, HueHTTPS))):
                self._settled_at[dispatch] = self.clock().mono
                self._pending_work[str(dispatch)]["closed"] = True

    def _stream_write(self, kind, deadline, token, invoke):
        self.bridge._serve_current(deadline)
        with self.bridge._lane(deadline, mutation=True):
            if kind != "stream" and not getattr(self.bridge._stream, "manages_rest_budget", False):
                self.bridge._slot("claim", deadline)
            known, external = self.bridge._guard(self, self.clock())
            if not known or external or not self._current(token):
                raise AdapterError("syncing" if external else "sync-unknown")
            dispatch = self._write_started(kind=kind)
            known, external = self.bridge._guard(self, self.clock())
            if self.clock().mono >= deadline or not known or external or not self._current(token):
                self._write_finished(dispatch)
                self._retire(dispatch)
                raise AdapterError("deadline-exceeded" if self.clock().mono >= deadline else
                                   "syncing" if external else "sync-unknown")
            previous_exchange = getattr(self.bridge._transport, "_exchange", None)
            try:
                if kind in ("claim", "release"):
                    with self.bridge._lock:
                        self._mode_command = dict(mode="streaming" if kind == "claim" else "normal",
                                                  until=deadline, pending=True, buffered=False)
                        if kind == "claim":
                            # Provisional local association only. Every guard
                            # still requires stream.owns() for the actual owner.
                            self.bridge._leases[self.binding.area] = self
                result = invoke(min(1, deadline - self.clock().mono))
            except Exception as error:
                if kind in ("claim", "release"):
                    self._mode_command = None
                from .hue_stream import StreamRefusal
                if isinstance(error, StreamRefusal):
                    if kind == "claim":
                        self.bridge._leases.pop(self.binding.area, None)
                    self._record_write(error.outcome)
                    self._retire(dispatch)
                    self.bridge._cancel(self)
                    raise AdapterError(error.word) from None
                exchange = getattr(error, "exchange", None)
                if exchange is None and kind == "claim" and isinstance(self.bridge._transport, HueHTTPS):
                    candidate = self.bridge._transport._exchange
                    if candidate is not previous_exchange:
                        exchange = candidate  # a completed but unclassified Start reply still has custody
                if exchange is not None:
                    self._drain_until[dispatch] = deadline + 30
                    self._exchanges[dispatch] = exchange
                    self.bridge._draining = (self, dispatch, exchange)
                self._record_write("uncertain")
                self.bridge._cancel(self, ambiguous=True, kind=kind)
                self._settle_stream_write(dispatch, kind)
                self._persist_uncertainty()
                raise AdapterError("ambiguous-command") from None
            finally:
                self._write_finished(dispatch)
            if result is not True:
                if kind in ("claim", "release"):
                    self._mode_command = None
                    if kind == "claim":
                        self.bridge._leases.pop(self.binding.area, None)
                if kind in ("claim", "release") and result is False:
                    self._record_write("definitely-rejected")
                    self._retire(dispatch)
                    self._busy = True
                    self.bridge._guard_at = None
                    self.bridge._cancel(self)
                    raise AdapterError("syncing")
                self._record_write("uncertain")
                with self.bridge._lock:
                    self._active_writes.add(dispatch)
                self.bridge._cancel(self, ambiguous=True, kind=kind)
                self._write_finished(dispatch)
                self._settle_stream_write(dispatch, kind)
                self._persist_uncertainty()
                raise AdapterError("ambiguous-command")
            if kind in ("claim", "release"):
                with self.bridge._lock:
                    self._mode_command["pending"] = False
                    self._mode_command["until"] = deadline + 2
            self._record_write("accepted")
            self._retire(dispatch)
            if self.clock().mono >= deadline or not self._current(token):
                self.bridge._cancel(self, queued=False)
                raise AdapterError("deadline-exceeded" if self.clock().mono >= deadline else "sync-unknown")
            return True

    @_mutation()
    def apply_colours(self, frame, *, context=None, start=False):
        deadline = context.deadline
        if start:
            self.check_start()
        with self._operation(deadline):
            self._allow()
            if type(start) is not bool:
                raise AdapterError("bad-request")
            # Frozen dataclasses still contain caller-owned colour dictionaries.
            # Detach the complete intent before any transport callback can race it.
            try:
                frame = deepcopy(frame)
            except Exception:
                raise AdapterError("bad-request") from None
            if (not isinstance(frame, ColourFrame) or not _number(frame.phase, 0, 1)
                    or frame.phase == 1 or not isinstance(frame.samples, tuple)
                    or not 1 <= len(frame.samples) <= MAX_FRAME_SAMPLES
                    or any(not isinstance(s, Sample) or not _colour(s.colour) for s in frame.samples)):
                raise AdapterError("bad-request")
            _settings(frame.settings)
            layout = self.read_layout()
            if layout.reason == "size-limit":
                raise AdapterError("layout-size-limit")
            if layout.status != "ready" or frame.layout_revision != layout.revision:
                raise AdapterError("cache-stale")
            expected = [p["id"] for p in layout.path["points"]]
            if [s.point for s in frame.samples] != expected:
                raise AdapterError("bad-request")
            self._snapshot(frame.samples, frame.settings, reserve=True)  # all bounds BEFORE claim or send
            if (not self.bridge.stream_supported or len(self.binding.channels) > 20
                    or not self._support.spatial or not self._support.colour):
                raise AdapterError("unsupported")
            if self._needs_start and not start:
                raise AdapterError("deadline-exceeded")
            if self._observed_state is None or any(s["on"] is None for s in self._observed_state):
                raise AdapterError("device-unreachable")
            if self.clock().mono < self.bridge._next_stream:
                raise AdapterError("deadline-exceeded")
            self._expected_writes = (1 + int(self.bridge._leases.get(self.binding.area) is not self)
                + (len(self.binding.elements) if start and any(s["on"] is False for s in self._observed_state) else 0))
            if start and self._observed_state is not None and any(s["on"] is False for s in self._observed_state):
                with self.bridge._lock:
                    self._generation += 1
                    self._calls.active["generation"] = self._generation
                    self._frame = self._ownership_baseline = None
                token = self._generation
                commands = [(element, dict(on=dict(on=True), dimming=dict(brightness=max(
                    frame.settings.brightness, self._brightness_min[element.light])), dynamics=dict(duration=0)))
                    for element in sorted(self.binding.elements, key=lambda e: e.id)]
                self._dispatch_lights(commands, deadline, token, release=False)
                # Acceptance is not a physical observation. Verify the new on
                # state before streaming, under the same deadline and budget.
                self._observe_lights(deadline, tickets={})
            if self._observed_state is None or any(s["on"] is not True for s in self._observed_state):
                raise AdapterError("device-unreachable")
            if self._frame is None:
                self._ownership_baseline = deepcopy(self._observed_state)
            token = self._generation
            area, stream = self.binding.area, self.bridge._stream
            # A continuing, verified lease may use ordered healthy events and the
            # <=2s guard (background reads <=1s). Start/claim ALWAYS uses REST.
            if self.bridge._leases.get(area) is not self:
                self._pace_claim(deadline)
            if self.bridge._leases.get(area) is not self or not self.bridge._events_healthy:
                self.bridge.authoritative(self, deadline, token)
            if self.bridge._leases.get(area) is not self:
                self._stream_write("claim", deadline, token,
                                   lambda timeout: stream.claim_if_idle(area, timeout=timeout))
                self.bridge._leases[area] = self
                self.bridge.authoritative(self, deadline, token)
            known, external = self.bridge._guard(self, self.clock())
            if not known or external or not self._current(token):
                self.bridge._cancel(self)
                raise AdapterError("syncing" if external else "sync-unknown")
            inverse = {local: wire for wire, local in self.binding.channels}
            channels = tuple((inverse[int(s.point.split(":")[1])], deepcopy(s.colour)) for s in frame.samples)
            self.bridge._next_stream = self.clock().mono + self.bridge.STREAM_INTERVAL
            self._stream_write("stream", deadline, token,
                               lambda timeout: stream.send(area, channels, brightness=frame.settings.brightness,
                                                           timeout=timeout))
            result = self._snapshot(frame.samples, frame.settings)
            if self.clock().mono >= deadline:
                self.bridge._cancel(self, queued=False)
                raise AdapterError("deadline-exceeded")
            if not self._current(token):
                raise AdapterError("sync-unknown")
            with self.bridge._lock:
                if self._generation != token:
                    raise AdapterError("sync-unknown")
                self._frame = deepcopy(result)
                self._calls.active["publication_generation"] = token
                self._needs_start = False
            return result

    def check_start(self):
        """Dispatch refusal independent of the public guard classification."""
        stream = self.bridge._stream
        if getattr(stream, "drop_look", None) is not None:
            stream.drop_look(self.binding)
            if stream.releasing(self.binding):
                _, external = self.bridge._guard(self, self.clock())
                raise AdapterError("syncing" if external else "sync-unknown")

    @_mutation()
    def play_effect(self, effect, settings, *, context=None):
        self._allow()
        raise AdapterError("unsupported")

    def _preflight_commands(self, commands, deadline, *, release=True):
        # Reject an inventory that cannot fit even with zero network latency,
        # before the first physical command. No reservation grants future safety.
        now = self.clock().mono
        rest, light, claim = self.bridge._next_rest, self.bridge._next_light, self.bridge._next_claim
        slots = ["read"]
        if release and self.bridge._leases.get(self.binding.area) is self:
            slots.append("claim")
        for _ in commands:
            slots.extend(("read", "light"))
        for kind in slots:
            now = max(now, rest, self.bridge._backoff_until,
                      light if kind == "light" else -math.inf,
                      claim if kind == "claim" else -math.inf)
            if now >= deadline:
                raise AdapterError("deadline-exceeded")
            rest = now + self.bridge.REST_INTERVAL
            if kind == "light":
                light = now + self.bridge.LIGHT_INTERVAL
            if kind == "claim":
                claim = now + self.bridge.CLAIM_INTERVAL

    def _pace_claim(self, deadline):
        # Place the authoritative two-second guard window AFTER an already
        # known claim/release pacing wait, within the original receipt budget.
        # The actual request still acquires its permit and consumes its slot.
        due = max(self.clock().mono, self.bridge._next_claim, self.bridge._backoff_until)
        if due >= deadline:
            raise AdapterError("deadline-exceeded")
        if due > self.clock().mono:
            self.bridge._wait(due - self.clock().mono)

    @_mutation()
    def set_power(self, on, *, colour=None, brightness=200, transition=2, stop=False, brightness_percent=None, context=None):
        self._listed()
        if type(on) is not bool or type(stop) is not bool:
            raise AdapterError("bad-request")
        if getattr(self.bridge._stream, "cancel_look", None) is not None:
            self.bridge._stream.cancel_look(self.binding)
        deadline = context.deadline
        with self._operation(deadline, look=True):
            self._listed()
            try:
                colour = deepcopy(colour)
            except Exception:
                raise AdapterError("bad-request") from None
            if (type(on) is not bool or not _integer(brightness, 1, 254)
                    or type(stop) is not bool
                    or not _number(transition, 0, 3600)
                    or colour is not None and not _colour(colour)):
                raise AdapterError("bad-request")
            with self.bridge._lock:
                self._generation += 1  # Stop cancels local output even if its unsafe look refuses.
                self._frame = None
                self._dispatch_cancelled = True
                stream = self.bridge._stream
                if (getattr(stream, "defer_look", None) is not None
                        and self.bridge._leases.get(self.binding.area) is self):
                    stream.cancel(self.binding.area)
            self._allow()
            if not self._support.on_off or on and colour is not None and not self._support.colour:
                raise AdapterError("unsupported")
            body = dict(on=dict(on=on), dynamics=dict(duration=round(transition * 1000)))
            if on:
                if brightness_percent is not None and not _integer(brightness_percent, 1, 100):
                    raise AdapterError("bad-request")
                body["dimming"] = dict(brightness=_rounded(brightness / 254 * 100) if brightness_percent is None
                                       else brightness_percent)
            commands = []
            for element in sorted(self.binding.elements, key=lambda e: e.id):
                command = deepcopy(body)
                if on and colour is not None:
                    _, supports_xy, supports_ct = self._light_features[element.light]
                    if "ct" in colour and supports_ct:
                        low, high = self._ct_bounds[element.light]
                        command["color_temperature"] = dict(mirek=min(high, max(low, colour["ct"])))
                    elif supports_xy:
                        command["color"] = dict(xy=_xy(colour))
                    else:
                        raise AdapterError("unsupported")
                if on:
                    command["dimming"]["brightness"] = max(
                        command["dimming"]["brightness"], self._brightness_min[element.light])
                commands.append((element, command))
            self._expected_writes = len(commands) + int(self.bridge._leases.get(self.binding.area) is self)
            stream = self.bridge._stream
            if getattr(stream, "defer_look", None) is not None and stream.defer_look(self,
                    dict(on=on, colour=colour, brightness=brightness, brightness_percent=brightness_percent)):
                return self._result(cancelled=True)  # accepted local pending intent, no wire receipt
            self._dispatch_lights(commands, deadline, _LookToken(self._look_epoch))

    def _dispatch_lights(self, commands, deadline, token, *, release=True):
        self._preflight_commands(commands, deadline, release=release)
        if release and self.bridge._leases.get(self.binding.area) is self:
            self._pace_claim(deadline)
        self.bridge.authoritative(self, deadline, token)
        area, stream = self.binding.area, self.bridge._stream
        if release and self.bridge._leases.get(area) is self:
            self._stream_write("release", deadline, token,
                               lambda timeout: stream.release_if_owned(area, timeout=timeout))
            self.bridge._leases.pop(area, None)
        # Explicit pinned lights only, never groups, Sync Box, discovery or effects.
        for element, command in commands:
            self.bridge.authoritative(self, deadline, token)
            result = self.bridge._request("PUT", "/clip/v2/resource/light/" + element.light,
                                          body=command, kind="light", deadline=deadline,
                                          adapter=self, fence=lambda: self._current(token) and all((
                                              self.bridge._guard(self, self.clock())[0],
                                              not self.bridge._guard(self, self.clock())[1])))
            if result["errors"]:
                _log_warnings(result["errors"])
        if not self._current(token):
            raise AdapterError("sync-unknown")

    @_mutation()
    def pairing_start(self, *, context=None):
        self._listed()
        return self.bridge.pairing_start(context=context)

    def pairing_status(self):
        with self.bridge._lock:
            return bool(self.bridge._paired)

    def close(self):
        self.bridge.close()

    def set_on_foreign(self, callback):
        """Private runtime cancellation hook; invoked outside snapshot locks."""
        self._on_cancel = lambda outcome: callback(outcome.generation)


_runtime_bridges = weakref.WeakValueDictionary()
_runtime_bridge_lock = threading.Lock()


class HueBridgeOnlyAdapter:
    """Pairable bridge authority with no reviewed physical output membership.

    Deliberately never registered in HueBridge's output/recovery set. It shares
    the bridge's jobs, authentication and custody, but cannot enroll an output.
    """
    verified_direct = False

    def __init__(self, config, *, bridge):
        if config.adapter != "hue" or config.mode != "direct":
            raise AdapterError("unsupported")
        self.config, self.bridge, self.clock = config, bridge, bridge.clock
        self._generation = 0

    def observe(self):
        with self.bridge._lock:
            return RouteObservation(selected="direct", direct_paired=self.bridge._paired,
                                    direct_health=self.bridge._health, checked_at=self.bridge._checked,
                                    supported=False)

    def snapshot(self):
        with self.bridge._lock:
            return AdapterSnapshot(self.observe(), self._generation, None, None)

    def truth(self, *, at=None):
        return connection_truth(self.config, self.observe(), at or self.clock())

    def capabilities(self, *, at=None):
        return capabilities(self.config, self.truth(at=at), Support(False, False, False, False), False, False)

    def read_layout(self, *, at=None):
        if self.config.listed_only:
            return Layout("unavailable", reason="listed-only")
        return Layout("unsupported", reason="not-supported")

    def read_effects(self, *, at=None):
        if self.config.listed_only:
            return Effects("unavailable", reason="listed-only")
        return Effects("unsupported", reason="not-supported")

    def read_frame(self):
        return dict(contract_version=3, light=self.config.light, frame=None)

    def effect_list_valid(self, *, at):
        return False

    def connection_refusal(self, *, mode, fallback):
        return "listed-only" if self.config.listed_only else "unsupported"

    def _refuse(self, *args, **kwargs):
        return DispatchResult("not-sent", error="listed-only" if self.config.listed_only else "unsupported")

    configure_connection = reconcile = apply_colours = play_effect = set_power = publish_frame = _refuse

    def cancel(self):
        if self.config.listed_only:
            return self._refuse()
        with self.bridge._lock:
            self._generation += 1
        return DispatchResult("accepted", cancelled=True)

    def clear_frame(self):
        return self._refuse() if self.config.listed_only else DispatchResult("accepted")

    def _context(self, context):
        if not isinstance(context, DispatchContext) or self.clock().mono >= context.deadline or context.is_current() is not True:
            raise AdapterError("deadline-exceeded")
        if self.bridge._closed:
            raise AdapterError("device-unreachable")

    def pairing_start(self, *, context=None):
        if self.config.listed_only:
            return self._refuse()
        try:
            self._context(context)
            reply = self.bridge.pairing_start(context=context)
            return DispatchResult("accepted", pairing=reply)
        except AdapterError as error:
            return DispatchResult("not-sent", error=error.word)
        except Exception:
            return DispatchResult("not-sent", error="internal")

    def pairing_status(self):
        return self.bridge.direct_paired

    def refresh(self, surface, *, context=None):
        try:
            self._context(context)
            if surface not in ("health", "current", "layout", "effect-list"):
                raise AdapterError("bad-request")
            if surface in ("health", "current"):
                attempt = self.clock()
                self.bridge._read_areas(context.deadline, fence=context.is_current)
                self._context(context)
                with self.bridge._lock:
                    self.bridge._health = self.clock().mono
                    self.bridge._checked = public_time(attempt.wall)
            return DispatchResult("accepted")
        except AdapterError as error:
            return DispatchResult("not-sent", error=error.word)
        except Exception:
            return DispatchResult("not-sent", error="internal")

    def set_on_foreign(self, callback):
        pass  # No output, playback, lease or uncertain command can be owned.

    def close(self):
        self.bridge.close()


def _runtime_credentials(path):
    """Lazy private-file authority, never configuration-inline or diagnostic data."""
    try:
        if not os.path.isabs(path) or os.path.normpath(path) != path:
            return None
        directory = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            parts = path.split("/")[1:]
            for part in parts[:-1]:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                os.close(directory)
                directory = child
            parent = os.fstat(directory)
            if parent.st_uid != os.getuid() or stat.S_IMODE(parent.st_mode) != 0o700:
                return None
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        finally:
            os.close(directory)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
                    or not 1 <= info.st_size <= 16384):
                return None
            raw = source.read(16385)
        if len(raw) > 16384:
            return None
        check_private_json_depth(raw)
        value = _decode(raw)
        if not isinstance(value, dict) or value.keys() != {"application_key", "client_key"}:
            return None
        return value
    except Exception:
        return None


def build_runtime_adapter(row):
    """Optional-runtime owning-lane seam; construction performs no file/network I/O.

    Accept a private runtime row or its ConstructionContext (row/clock/close
    hooks). The row has public.adapter, endpoint.address/port, credential.path
    and options.
    options contains bridge_id, bridge_mac, an optional reviewed binding
    (HueBinding or its exact dataclass JSON shape), and recovery_directory. The host
    must admit these options and schedule the bridge's guard/events/pairing jobs.
    Authority is provisioned in the private credential file; this seam never
    rewrites that deployment-owned file. Commissioned construction probes the codec.
    Direct streaming remains unsupported until operator commissioning.
    """
    try:
        construction = row if hasattr(row, "row") else None
        if construction is not None:
            row = construction.row
        config, options = row.public.adapter, row.options
        if config.adapter != "hue" or config.mode != "direct" or config.listed_only:
            raise AdapterError("unsupported" if not config.listed_only else "listed-only")
        required = {"bridge_id", "bridge_mac", "recovery_directory"}
        if not isinstance(options, dict) or not required <= options.keys() or options.keys() - required - {"binding"}:
            raise AdapterError("bad-request")
        if not all(isinstance(options[key], str) for key in ("bridge_id", "bridge_mac")):
            raise AdapterError("bad-request")
        address = str(ipaddress.IPv4Address(row.endpoint.address))
        if address != row.endpoint.address or not _integer(row.endpoint.port, 1, 65535):
            raise AdapterError("bad-request")
        endpoint = f"https://{address}:{row.endpoint.port}"
        path, directory = os.fspath(row.credential.path), os.fspath(options["recovery_directory"])
        if any(not os.path.isabs(p) or os.path.normpath(p) != p for p in (path, directory)):
            raise AdapterError("bad-request")
        binding = options.get("binding")
        if isinstance(binding, dict):
            if binding.keys() != {"area", "elements", "channels", "strip_order"}:
                raise AdapterError("bad-request")
            binding = HueBinding(binding["area"], tuple(HueElement(**e) for e in binding["elements"]),
                tuple(tuple(pair) for pair in binding["channels"]), tuple(binding["strip_order"]))
        if "binding" in options and not isinstance(binding, HueBinding):
            raise AdapterError("bad-request")
        controller = getattr(construction, "controller", None)
        custody = controller().custody if callable(controller) else None
        def load_credentials():
            if custody is None:
                return _runtime_credentials(path)
            try:
                material = custody.load()
                return _decode(material) if material is not None else None
            except AdapterError as error:
                if error.word == "device-unreachable":
                    # Custody's non-blocking lock is occupied. Treat it like
                    # a busy request lane: retry without invalidating guards.
                    raise AdapterError("deadline-exceeded") from None
                if error.word == "not-paired":
                    return None  # absent/invalid authority, unlike a busy lock
                raise
        transport = HueHTTPS(endpoint, bridge_id=options["bridge_id"], bridge_mac=options["bridge_mac"],
                             load_credentials=load_credentials)
        key = (options["bridge_id"], endpoint, path, directory)
        owner = config.credential_owner
        with _runtime_bridge_lock:
            bridge = _runtime_bridges.get(key)
            if bridge is None or bridge._closed:
                bridge = HueBridge(transport, owner=owner, recovery=HueRecoveryJournal(directory),
                                   clock=construction.clock if construction else system_clock)
                _runtime_bridges[key] = bridge
            adapter = (HueAdapter(config, bridge=bridge, binding=binding) if binding is not None
                       else HueBridgeOnlyAdapter(config, bridge=bridge))
            if construction is not None:
                construction.register_close(bridge.close)
                adapter.set_on_foreign(construction.on_foreign)
            return adapter
    except AdapterError:
        raise
    except Exception:
        raise AdapterError("bad-request") from None
