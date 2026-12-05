"""Guarded CLIP v2 adapter; inert construction, private bindings, no discovery.

Scheduler calls refresh()/bridge.poll_pairing()/bridge.pump_events(); readers
never perform I/O. Share ONE HueBridge per physical bridge, including areas.
The production HTTPS transport deliberately cannot claim entertainment: a
reviewed non-stealing claim implementation AND DTLS codec must be injected.
An unconditional CLIP action=start is not a safe claim primitive (§7).
"""

from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from decimal import Decimal, ROUND_HALF_EVEN
import colorsys
import http.client
import json
import math
import re
import ssl
import threading
import time
from urllib.parse import urlsplit

from .base import (
    AdapterConfig, AdapterError, ColourFrame, Effects, GUARD_VALID_SECONDS,
    Layout, LayoutCache, MAX_FRAME_SAMPLES, MAX_RAW_BYTES, Moment, PairingReply,
    PlaySettings, RouteObservation, Sample, Support, canonical_bytes,
    capabilities, connection_truth, fresh, require_fits, revision, valid_text,
)


def system_clock():
    return Moment(time.time(), time.monotonic())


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


class _DeadlineReader:
    """Absolute read deadline, including slow headers/body/chunk boundaries.

    Socket timeouts alone reset after every received byte. Use read1 and reset
    the socket timeout to the remaining window on each actual read instead.
    """

    def __init__(self, raw, sock, deadline):
        self._raw, self._sock, self._deadline = raw, sock, deadline

    def _read1(self, size):
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError()
        self._sock.settimeout(remaining)
        data = self._raw.read1(size)
        if time.monotonic() >= self._deadline:
            raise TimeoutError()
        return data

    def read(self, size):
        parts, count = [], 0
        while count < size:
            part = self._read1(size - count)
            if not part:
                break
            parts.append(part)
            count += len(part)
        return b"".join(parts)

    def readline(self, limit=-1):
        limit = MAX_RAW_BYTES + 1 if limit < 0 else limit
        result = bytearray()
        while len(result) < limit:
            byte = self._read1(1)
            result.extend(byte)
            if not byte or byte == b"\n":
                break
        return bytes(result)

    def close(self):
        self._raw.close()


class HueHTTPS:
    """Direct HTTPS only; verified TLS, no proxies, redirects or protocol logs.

    load_credentials() is a private configured store reader returning a mapping
    with application_key/client_key. No API accepts a credential or a path.
    The private caller may supply a bridge-specific trusted SSL context.
    Tests inject a transport instead of disabling TLS verification.
    """

    def __init__(self, endpoint="https://127.0.0.1", *, load_credentials=lambda: None,
                 context=None):
        try:
            parsed = urlsplit(endpoint)
            if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                    or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
                raise ValueError()
            self._host, self._port = parsed.hostname, parsed.port or 443
            self._context = context
            if context is not None and (context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname):
                raise ValueError()
        except Exception:
            raise AdapterError("bad-request") from None
        self._load = load_credentials

    def _key(self):
        try:
            value = self._load()
            if (not isinstance(value, dict) or not isinstance(value.get("application_key"), str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value["application_key"])
                    or not isinstance(value.get("client_key"), str)
                    or not re.fullmatch(r"[0-9a-fA-F]{32}", value["client_key"])):
                return None
            return value["application_key"]
        except Exception:
            return None

    @staticmethod
    def _allowed(method, path, body):
        root = "/clip/v2/resource/"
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
        connection = http.client.HTTPSConnection(self._host, self._port,
                                                 context=self._context or ssl.create_default_context(), timeout=timeout)
        class Response(http.client.HTTPResponse):
            def __init__(self, sock, *args, **kwargs):
                super().__init__(sock, *args, **kwargs)
                self.fp = _DeadlineReader(self.fp, sock, deadline)
        connection.response_class = Response
        return connection

    def request(self, method, path, body=None, *, timeout=2, application_key=None):
        if not self._allowed(method, path, body) or not _number(timeout, .000001, 3):
            raise AdapterError("unsupported")
        connection = None
        try:
            key = application_key if application_key is not None else self._key()
            if path != "/api" and key is None:
                return ClipReply(401, None)
            headers = {"Accept": "application/json"}
            if key is not None and path != "/api":
                headers["hue-application-key"] = key
            payload = None if body is None else canonical_bytes(body)
            if payload is not None:
                headers["Content-Type"] = "application/json"
            connection = self._connection(timeout)
            connection.request(method, path, payload, headers)
            response = connection.getresponse()
            raw = response.read(MAX_RAW_BYTES + 1)
            retry = response.getheader("Retry-After")
            try:
                retry = float(retry)
            except (TypeError, ValueError):
                retry = None
            return ClipReply(response.status, _decode(raw) if raw else None, retry)
        except Exception:
            # Never include/chains a URL, header, auth response or raw exception.
            raise AdapterError("ambiguous-command" if method == "PUT" else "device-unreachable") from None
        finally:
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass

    def events(self, *, timeout=2):
        """One bounded SSE connection. EOF/failure requires explicit reconciliation.

        A scheduler may reconnect under its own bounded schedule. No Last-Event-ID
        replay is treated as fresh authority; dispatch always rechecks by REST.
        """
        connection = None
        try:
            key = self._key()
            if key is None:
                raise ValueError()
            connection = self._connection(timeout)
            connection.request("GET", "/eventstream/clip/v2", headers={
                "Accept": "text/event-stream", "hue-application-key": key})
            response = connection.getresponse()
            if response.status != 200 or response.getheader("Content-Type", "").split(";")[0] != "text/event-stream":
                raise ValueError()
            data, event_id, size = [], None, 0
            while True:
                line = response.readline(MAX_RAW_BYTES + 1)
                if not line:
                    return
                size += len(line)
                if size > MAX_RAW_BYTES:
                    raise ValueError()
                line = line.rstrip(b"\r\n")
                if not line:
                    if data:
                        yield event_id, _decode(b"\n".join(data))
                    data, event_id, size = [], None, 0
                elif line.startswith(b"id:"):
                    event_id = line[3:].strip().decode("ascii")
                    if not event_id or len(event_id) > 256:
                        raise ValueError()
                elif line.startswith(b"data:"):
                    data.append(line[5:].lstrip(b" "))
        except Exception:
            raise AdapterError("sync-unknown") from None
        finally:
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass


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


def tv_path(geometry):
    """Contract TV polyline, closed by virtual bottom; no angular ranking.

    This pure function can also replan validated owner coordinates in the
    layout-overlay worker; the adapter publishes device coordinates only.
    """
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
    release a different owner. Neither production claim nor DTLS is faked here.
    """

    REST_INTERVAL = 1 / 8
    LIGHT_INTERVAL = 1 / 6
    CLAIM_INTERVAL = 2
    STREAM_INTERVAL = .05

    def __init__(self, transport, *, owner="reference", clock=system_clock,
                 wait=time.sleep, store=None, stream=None):
        self._transport, self._owner = transport, owner
        self.clock, self._wait, self._store, self._stream = clock, wait, store, stream
        self._lock = threading.RLock()
        self._next_rest = self._next_light = self._next_claim = self._next_stream = -math.inf
        self._backoff_until, self._failures = -math.inf, 0
        self._paired, self._health, self._checked = False, None, None
        self._areas, self._guard_at = {}, None
        self._adapters, self._leases = [], {}
        self._job, self._last_event = None, None
        self._events_healthy = False

    @property
    def stream_supported(self):
        return (self._stream is not None
                and getattr(self._stream, "reviewed_nonstealing", False) is True
                and getattr(self._stream, "reviewed_codec", False) is True)

    def register(self, adapter):
        if adapter.config.credential_owner != self._owner:
            raise AdapterError("bad-request")
        outputs = {e.light for e in adapter.binding.elements}
        if any(outputs.intersection(e.light for e in other.binding.elements) for other in self._adapters):
            raise AdapterError("bad-request")
        self._adapters.append(adapter)

    def _cancel(self, adapter, *, ambiguous=False):
        adapter._generation += 1
        adapter._frame = None
        adapter._ambiguous |= ambiguous
        if self._leases.get(adapter.binding.area) is adapter:
            try:
                self._stream.cancel(adapter.binding.area)  # closes LOCAL work only
            except Exception:
                pass

    def _cancel_all(self, *, ambiguous=False):
        for adapter in self._adapters:
            self._cancel(adapter, ambiguous=ambiguous)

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
                 fence=lambda: True):
        self._slot(kind, deadline)
        if not fence():
            raise AdapterError("sync-unknown")
        try:
            reply = self._transport.request(method, path, body,
                                            timeout=min(2, deadline - self.clock().mono),
                                            application_key=application_key)
        except Exception:
            self._health = None
            self._cancel_all(ambiguous=method == "PUT")
            raise AdapterError("ambiguous-command" if method == "PUT" else "device-unreachable") from None
        if self.clock().mono >= deadline or not fence():
            self._cancel_all(ambiguous=method == "PUT")
            raise AdapterError("ambiguous-command" if method == "PUT" else "deadline-exceeded")
        if not isinstance(reply, ClipReply) or not _integer(reply.status, 100, 599):
            self._cancel_all(ambiguous=method == "PUT")
            raise AdapterError("ambiguous-command" if method == "PUT" else "device-unreachable")
        if reply.status in (401, 403):
            self._paired = False
            self._health = self.clock().mono  # response proves reachability, not authority
            self._job = None
            self._cancel_all()
            raise AdapterError("not-paired")
        if reply.status == 429:
            retry = reply.retry_after
            delay = retry if _number(retry, 0, 60) else (1, 2, 4, 8, 16, 30)[min(self._failures, 5)]
            self._failures += 1
            self._backoff_until = self.clock().mono + delay
            self._cancel_all()
            raise AdapterError("deadline-exceeded")
        if not 200 <= reply.status < 300:
            self._health = None
            self._cancel_all(ambiguous=method == "PUT")
            raise AdapterError("ambiguous-command" if method == "PUT" else "device-unreachable")
        try:
            if len(canonical_bytes(reply.body)) > MAX_RAW_BYTES:
                raise ValueError()
        except Exception:
            self._cancel_all(ambiguous=method == "PUT")
            raise AdapterError("ambiguous-command" if method == "PUT" else "device-unreachable") from None
        self._failures = 0
        return reply.body

    def _read(self, kind, deadline, **kwargs):
        return _resources(self._request("GET", "/clip/v2/resource/" + kind,
                                        deadline=deadline, **kwargs), kind)

    def _guard(self, adapter, at):
        """Pure guard projection; foreign known activity outranks stale authority."""
        binding = adapter.binding
        selected = self._areas.get(binding.area)
        if selected is None:
            return False, adapter._busy
        try:
            expected = {e.service for e in binding.elements}
            if (_services(selected) != expected
                    or {c["channel_id"] for c in selected["channels"]} != set(dict(binding.channels))):
                return False, False
            known = fresh(self._guard_at, at.mono, GUARD_VALID_SECONDS)
            external = adapter._busy
            for identity, area in self._areas.items():
                if not expected.intersection(_services(area)):
                    continue
                status, streamer = area.get("status"), area.get("active_streamer")
                if status not in ("active", "inactive") or status == "inactive" and streamer is not None:
                    known = False
                elif status == "active":
                    own = (identity == binding.area and self._leases.get(identity) is adapter
                           and self.stream_supported and self._stream.owns(identity, streamer))
                    external |= not own
            return known, external
        except Exception:
            return False, False

    def _read_areas(self, deadline, *, fence=lambda: True):
        areas = self._read("entertainment_configuration", deadline, fence=fence)
        # A collection read finds overlapping configurations without guessing IDs.
        for area in areas.values():
            _services(area)
        self._areas, self._guard_at = areas, self.clock().mono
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
                    self._cancel(adapter)
        return areas

    def authoritative(self, adapter, deadline, token):
        try:
            self._read_areas(min(deadline, self.clock().mono + 2),
                             fence=lambda: adapter._current(token))
        except AdapterError as error:
            if error.word == "not-paired":
                raise
            raise AdapterError("sync-unknown") from None
        known, external = self._guard(adapter, self.clock())
        if external:
            raise AdapterError("syncing")
        if not known or not adapter._current(token):
            raise AdapterError("sync-unknown")

    def event_lost(self):
        with self._lock:
            self._events_healthy = False
            self._guard_at = None
            self._last_event = None
            self._cancel_all()

    def ingest_event(self, event_id, envelope):
        """Locally filter bridge-wide SSE before touching a logical light.

        SSE IDs are opaque, not a made-up numeric sequence. Duplicate/replayed
        IDs fail closed. Discontinuity/EOF invalidates the guard; a serialized
        collection read is required before dispatch, even with healthy events.
        """
        with self._lock:
            if (not isinstance(event_id, str) or not event_id or len(event_id) > 256
                    or event_id == self._last_event or not isinstance(envelope, list)):
                self.event_lost()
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
                                if event.get("type") != "update" or "channels" in update:
                                    self.event_lost()
                                continue
                            old = self._areas[identity]
                            relevant = [a for a in self._adapters if
                                        {e.service for e in a.binding.elements}.intersection(_services(old))]
                            if not relevant:
                                continue
                            if event.get("type") != "update":
                                self.event_lost()
                                continue
                            self._areas[identity] = dict(old, **deepcopy(update))
                            # Sparse events never renew complete guard freshness.
                            for adapter in relevant:
                                if (self._leases.get(identity) is adapter
                                        and self._areas[identity].get("status") != "active"):
                                    self._cancel(adapter)
                                    self._leases.pop(identity, None)
                                if "channels" in update or "locations" in update:
                                    adapter._layout_invalid = True
                                    self._cancel(adapter)
                                known, external = self._guard(adapter, self.clock())
                                if not known or external:
                                    self._cancel(adapter)
                        elif kind in ("light", "device", "entertainment"):
                            for adapter in self._adapters:
                                allowed = {getattr(e, {"light": "light", "device": "device",
                                                      "entertainment": "service"}[kind]) for e in adapter.binding.elements}
                                if identity in allowed:
                                    # No trustworthy echo classification yet: ordinary external
                                    # changes cancel owned animation instead of repainting a person.
                                    self._cancel(adapter)
                                    if kind != "light" or "owner" in update or "gradient" in update:
                                        adapter._layout_invalid = True
                if self._last_event == event_id:
                    self._events_healthy = True
            except Exception:
                self.event_lost()

    def pump_events(self, *, limit=64):
        """Scheduler-owned bounded event batch; never launched by a reader."""
        try:
            for count, (event_id, envelope) in enumerate(self._transport.events(timeout=2)):
                self.ingest_event(event_id, envelope)
                if count + 1 >= limit:
                    break
        except Exception:
            pass
        finally:
            # Closing a bounded stream creates a gap. Do not retain false health.
            self.event_lost()

    def pairing_start(self):
        with self._lock:
            if self._paired:
                return PairingReply(200, True)
            now = self.clock().mono
            if self._job is not None and now < self._job.deadline:
                return PairingReply(202, False)
            if max(self._next_rest, self._backoff_until) >= now + 3:
                raise AdapterError("device-unreachable")
            self._job = _PairJob(now + 30, now)
            return PairingReply(202, False)

    def poll_pairing(self):
        """Scheduler-only, <=one POST/2s, FIRST-202 absolute 30s fence."""
        with self._lock:
            job = self._job
            if job is None:
                return False
            current = lambda: self._job is job and self.clock().mono < job.deadline
            if not current():
                self._job = None
                return False
            if job.saving or self.clock().mono < job.next_poll:
                return False
            job.next_poll = self.clock().mono + 2
            try:
                network_deadline = min(job.deadline, self.clock().mono + 2.5)
                reply = self._request("POST", "/api", body={"devicetype": "lightycon#local", "generateclientkey": True},
                                      deadline=network_deadline, fence=current)
                if not isinstance(reply, list) or len(reply) != 1 or not isinstance(reply[0], dict):
                    raise ValueError()
                if reply[0].get("error", {}).get("type") == 101:
                    # The link button is not pressed yet; no key was minted.
                    job.next_poll = max(job.next_poll, self.clock().mono + 2)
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


class HueAdapter:
    """Direct Hue implementation of base.Adapter; HA uses its separate adapter.

    Private configuration fixes every output and local index. No light name,
    product-name inference, discovery response or event can enroll an output.
    is_current is the controller's route/generation fence; cancellation is also
    enforced internally for guard loss, layout changes and uncertain writes.
    """

    def __init__(self, config: AdapterConfig, *, bridge: HueBridge, binding: HueBinding,
                 is_current=lambda: True):
        if config.adapter != "hue" or config.mode != "direct":
            raise AdapterError("unsupported")
        self.config, self.bridge, self.binding = config, bridge, binding
        self.clock, self._is_current = bridge.clock, is_current
        self._layout, self._frame, self._membership = None, None, None
        self._layout_reason = "device-unreachable"
        self._layout_invalid = self._ambiguous = self._busy = False
        self._support = Support(False, False, False, False)
        self._light_features = {}
        self._generation = 0
        bridge.register(self)

    @staticmethod
    def _member_signature(area):
        return revision(sorted((c["channel_id"], sorted(
            (_ref(m["service"], "entertainment"), m["index"]) for m in c["members"]))
                               for c in area["channels"]))

    def _current(self, token):
        try:
            return self._generation == token and self._is_current() is True
        except Exception:
            return False

    def _observation(self, at):
        known, external = self.bridge._guard(self, at)
        return RouteObservation(selected="direct", direct_paired=self.bridge._paired,
                                direct_health=self.bridge._health, checked_at=self.bridge._checked,
                                guard_known=known, external_sync=external, ambiguous=self._ambiguous)

    def observe(self):
        with self.bridge._lock:
            return self._observation(self.clock())

    def truth(self, *, at=None):
        with self.bridge._lock:
            now = at or self.clock()
            return connection_truth(self.config, self._observation(now), now)

    def capabilities(self, *, at=None):
        with self.bridge._lock:
            now = at or self.clock()
            return capabilities(self.config, self.truth(at=now),
                                replace(self._support, spatial=self._support.spatial and self.bridge.stream_supported),
                                self.read_layout(at=now).status == "ready", False)

    def _record_support(self, lights):
        self._support = Support(False, False, False, False)
        self._light_features = {}
        features = {}
        for element in self.binding.elements:
            light = lights.get(element.light, {})
            if _ref(light.get("owner"), "device") != element.device:
                raise AdapterError("bad-request")
            on = light.get("on")
            colour = light.get("color")
            xy = colour.get("xy") if isinstance(colour, dict) else None
            ct = light.get("color_temperature")
            schema = ct.get("mirek_schema") if isinstance(ct, dict) else None
            ct_known = (isinstance(ct, dict) and ("mirek" in ct and _integer(ct["mirek"], 153, 500)
                        or isinstance(schema, dict) and _integer(schema.get("mirek_minimum"), 153, 500)
                        and _integer(schema.get("mirek_maximum"), schema["mirek_minimum"], 500)))
            features[element.light] = (
                isinstance(on, dict) and type(on.get("on")) is bool,
                isinstance(xy, dict) and all(_number(xy.get(k), 0, 1) for k in ("x", "y")),
                ct_known)
        self._light_features = features
        self._support = Support(all(v[0] for v in features.values()),
                                all(v[1] or v[2] for v in features.values()), False,
                                all(v[1] for v in features.values()))

    def refresh(self, surface):
        if surface not in ("health", "layout", "effect-list", "current"):
            raise AdapterError("bad-request")
        if surface == "effect-list":
            return  # Hue native effects are outside this version.
        with self.bridge._lock:
            deadline = self.clock().mono + 3
            if surface == "health":
                self.bridge._checked = _rounded(self.clock().wall)
            try:
                areas = self.bridge._read_areas(deadline)
                self.bridge._paired = True  # successful authenticated CLIP read only
                if surface == "health":
                    self._record_support(self.bridge._read("light", deadline))
                    self.bridge._health = self.clock().mono
                if surface == "layout":
                    area = areas.get(self.binding.area)
                    if area is None:
                        raise AdapterError("bad-request")
                    membership = self._member_signature(area)
                    if self._membership is not None and membership != self._membership:
                        # Reusing a local point for changed physical membership needs
                        # explicit private configuration/overlay repair, not a poll.
                        raise AdapterError("bad-request")
                    lights = self.bridge._read("light", deadline)
                    self._record_support(lights)
                    services = self.bridge._read("entertainment", deadline)
                    devices = self.bridge._read("device", deadline)
                    geometry, path = build_layout(self.binding, area, lights, services, devices)
                    cache = LayoutCache(geometry, path, self.clock())
                    require_fits(cache.read(self.clock()).envelope(self.config.light))
                    if self._layout is not None and cache.read(self.clock()).revision != self._layout.read(self.clock()).revision:
                        self.bridge._cancel(self)
                    self._layout, self._membership = cache, membership
                    self._layout_invalid, self._layout_reason = False, None
            except AdapterError as error:
                if surface == "health":
                    if error.word != "not-paired":
                        self.bridge._health = None
                    self.bridge._guard_at = None
                    self.bridge._cancel_all()
                elif surface == "layout":
                    if error.word in ("bad-request", "size-limit"):
                        self._layout = None
                        self._layout_invalid = True
                        self._layout_reason = "size-limit" if error.word == "size-limit" else "invalid-layout"
                        self.bridge._cancel(self)
                    elif self._layout is not None:
                        self._layout = replace(self._layout, failed=True)
                    else:
                        self._layout_reason = "not-paired" if error.word == "not-paired" else "device-unreachable"
                else:
                    self.bridge.event_lost()
            except Exception:
                # Vendor schema failures remain fixed diagnostics, never raw values.
                self._layout, self._layout_invalid, self._layout_reason = None, True, "invalid-layout"
                self.bridge._cancel(self)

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
        truth = self.truth()
        if truth.state != "ready":
            raise AdapterError(truth.connection["blocked"] or "device-unreachable")

    def _snapshot(self, samples, settings, *, reserve=False):
        sent = dict(at=253402300799.9999 if reserve else _rounded(self.clock().wall),
                    route="direct", **asdict(settings), effect=None, confirmation="handoff")
        public = [asdict(s) for s in samples]
        result = dict(sent=dict(sent, frame=revision(dict(sent=sent, samples=public))), samples=public)
        require_fits(dict(contract_version=3, light=self.config.light, frame=result))
        return result

    def apply_colours(self, frame):
        with self.bridge._lock:
            self._allow()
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
            if not self.bridge.stream_supported or not self._support.spatial or not self._support.colour:
                raise AdapterError("unsupported")
            token, deadline = self._generation, self.clock().mono + 3
            if self.clock().mono < self.bridge._next_stream:
                raise AdapterError("deadline-exceeded")  # scheduler coalesces, no old frame queue
            area, stream = self.binding.area, self.bridge._stream
            # A continuing, verified lease may use ordered healthy events and the
            # <=2s guard (background reads <=1s). Start/claim ALWAYS uses REST.
            if self.bridge._leases.get(area) is not self or not self.bridge._events_healthy:
                self.bridge.authoritative(self, deadline, token)
            if self.bridge._leases.get(area) is not self:
                self.bridge._slot("claim", deadline)
                if not self._current(token) or not self.bridge._guard(self, self.clock())[0]:
                    raise AdapterError("sync-unknown")
                try:
                    claimed = stream.claim_if_idle(area, timeout=min(2, deadline - self.clock().mono))
                except Exception:
                    self.bridge._cancel(self, ambiguous=True)
                    raise AdapterError("ambiguous-command") from None
                if claimed is not True:
                    # Busy never triggers stop/start or a second claim.
                    self._busy = True
                    self.bridge._guard_at = None
                    self.bridge._cancel(self)
                    raise AdapterError("syncing")
                if self.clock().mono >= deadline or not self._current(token):
                    self.bridge._cancel(self, ambiguous=True)
                    raise AdapterError("ambiguous-command")
                self.bridge._leases[area] = self
                self.bridge.authoritative(self, deadline, token)
            known, external = self.bridge._guard(self, self.clock())
            if not known or external or not self._current(token):
                self.bridge._cancel(self)
                raise AdapterError("syncing" if external else "sync-unknown")
            inverse = {local: wire for wire, local in self.binding.channels}
            channels = tuple((inverse[int(s.point.split(":")[1])], deepcopy(s.colour)) for s in frame.samples)
            self.bridge._next_stream = self.clock().mono + self.bridge.STREAM_INTERVAL
            try:
                sent = stream.send(area, channels, brightness=frame.settings.brightness,
                                   timeout=min(2, deadline - self.clock().mono))
            except Exception:
                self.bridge._cancel(self, ambiguous=True)
                raise AdapterError("ambiguous-command") from None
            if sent is not True or self.clock().mono >= deadline or not self._current(token):
                self.bridge._cancel(self, ambiguous=True)
                raise AdapterError("ambiguous-command")
            result = self._snapshot(frame.samples, frame.settings)
            self._frame = deepcopy(result)
            return result

    def play_effect(self, effect, settings):
        self._allow()
        raise AdapterError("unsupported")

    def set_power(self, on, *, colour=None, brightness=200, transition=2):
        with self.bridge._lock:
            self._listed()
            try:
                colour = deepcopy(colour)
            except Exception:
                raise AdapterError("bad-request") from None
            if (type(on) is not bool or not _integer(brightness, 1, 254)
                    or not _number(transition, 0, 3600)
                    or colour is not None and not _colour(colour)):
                raise AdapterError("bad-request")
            self._generation += 1  # Stop cancels local output even if its unsafe look refuses.
            self._frame = None
            self._allow()
            if not self._support.on_off or on and colour is not None and not self._support.colour:
                raise AdapterError("unsupported")
            body = dict(on=dict(on=on), dynamics=dict(duration=round(transition * 1000)))
            if on:
                body["dimming"] = dict(brightness=_rounded(brightness / 254 * 100))
            commands = []
            for element in sorted(self.binding.elements, key=lambda e: e.id):
                command = deepcopy(body)
                if on and colour is not None:
                    _, supports_xy, supports_ct = self._light_features[element.light]
                    if "ct" in colour and supports_ct:
                        command["color_temperature"] = dict(mirek=colour["ct"])
                    elif supports_xy:
                        command["color"] = dict(xy=_xy(colour))
                    else:
                        raise AdapterError("unsupported")
                commands.append((element, command))
            token, deadline = self._generation, self.clock().mono + 3
            self.bridge.authoritative(self, deadline, token)
            area, stream = self.binding.area, self.bridge._stream
            if self.bridge._leases.get(area) is self:
                self.bridge._slot("claim", deadline)
                known, external = self.bridge._guard(self, self.clock())
                if not known or external or not self._current(token):
                    raise AdapterError("syncing" if external else "sync-unknown")
                try:
                    released = stream.release_if_owned(area, timeout=min(2, deadline - self.clock().mono))
                except Exception:
                    self.bridge._cancel(self, ambiguous=True)
                    raise AdapterError("ambiguous-command") from None
                self.bridge._leases.pop(area, None)
                if released is not True:
                    self.bridge._cancel(self)
                    raise AdapterError("syncing")
            # Explicit pinned lights only, never groups, Sync Box, discovery or effects.
            for element, command in commands:
                self.bridge.authoritative(self, deadline, token)
                result = self.bridge._request("PUT", "/clip/v2/resource/light/" + element.light,
                                              body=command, kind="light", deadline=deadline,
                                              fence=lambda: self._current(token) and all((
                                                  self.bridge._guard(self, self.clock())[0],
                                                  not self.bridge._guard(self, self.clock())[1])))
                if not isinstance(result, dict) or result.get("errors") != []:
                    self.bridge._cancel(self, ambiguous=True)
                    raise AdapterError("ambiguous-command")

    def pairing_start(self):
        self._listed()
        return self.bridge.pairing_start()

    def pairing_status(self):
        with self.bridge._lock:
            return bool(self.bridge._paired)
