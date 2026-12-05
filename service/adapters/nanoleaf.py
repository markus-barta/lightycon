"""Nanoleaf OpenAPI v1 adapter; no discovery, sockets, files or import-time I/O.

Inject a private HTTP transport and credential callbacks. The transport maps the
closed relative resources below to its reviewed controller, inserts credentials
without logging URLs, bounds reads to MAX_RAW_BYTES and honors timeout/fences.
Only an explicitly verified Canvas fixture enables temporary per-panel output.
The scheduler calls refresh()/pairing_tick(); all public projections are passive.
"""

import colorsys
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
import json
import math
import re
import threading
import time
from typing import Protocol

from .base import (
    AdapterConfig, AdapterError, ColourFrame, EffectCurrent, EffectRef, Effects,
    EffectsCache, Layout, LayoutCache, MAX_FRAME_SAMPLES, MAX_RAW_BYTES, Moment,
    PairingReply, PlaySettings, RouteObservation, Sample, Support, capabilities,
    connection_truth, require_fits, revision, valid_text,
)


@dataclass(frozen=True)
class HTTPReply:
    status: int
    body: bytes = field(default=b"", repr=False)
    retry_after: float | None = None


class TransportFailure(Exception):
    """Value-free transport outcome. False requires proof no bytes were sent."""

    def __init__(self, *, may_have_sent):
        self.may_have_sent = may_have_sent is not False
        super().__init__("transport-failure")


class _IOFailure(AdapterError):
    """A real failed observation, distinct from local refusal or HTTP status."""


class _DeferredRequest(AdapterError):
    """A definite throttle/server reply; it is not evidence of lost transport."""


class HTTPTransport(Protocol):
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
        """
        ...


def _number(value, low, high):
    return type(value) in (int, float) and math.isfinite(value) and low <= value <= high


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

    def call(self, operation, *, deadline, is_current, bulk=False):
        if not self._lock.acquire(blocking=False):
            raise AdapterError("deadline-exceeded")
        try:
            now = self.clock().mono
            ready = max(now, self._http, self._blocked, self._bulk if bulk else now)
            if ready >= deadline or not is_current():
                raise AdapterError("deadline-exceeded")
            if ready > now:
                self.wait(ready - now)
            now = self.clock().mono
            if now < ready or now >= deadline or not is_current():
                raise AdapterError("deadline-exceeded")
            self._http = now + .5
            if bulk:
                self._bulk = now + 1
            return operation(deadline - now)
        finally:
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
# spatial output. No manufacturer side-length table overrides the contract's
# explicit zero -> 1 layout-unit placeholder rule.
SHAPES = {0: "triangle", 1: "accessory", 2: "square", 3: "square", 4: "square",
          7: "hexagon", 8: "triangle", 9: "mini-triangle", 12: "accessory",
          14: "hexagon", 16: "point", 17: "line", 18: "line",
          19: "accessory", 20: "accessory"}

# Vendor OpenAPI v1 shapeType -> side length (layout units), reference ONLY.
# A contract amendment is proposed to use these for firmware >=5's zero field.
# Until approved, output still uses the binding zero -> 1 placeholder. None is
# vendor N/A; type 15 has two documented sides. This table is deliberately unused.
VENDOR_SIDE_LENGTHS = {
    0: 150, 1: None, 2: 100, 3: 100, 4: 100, 7: 67, 8: 134, 9: 67,
    12: None, 14: 134, 15: (33.5, 58), 16: 11, 17: 154, 18: 77,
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
    size = 1 if native_size == 0 else size
    if size < .0001:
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
        emitting = shape not in ("accessory", "unknown")
        safe = safe and shape in ("square", "triangle", "mini-triangle", "hexagon", "accessory")
        panels.append(dict(id=row["panelId"], x=number(row.get("x")), y=-number(row.get("y")),
                           orientation=_rounded(-number(row.get("o")) % 360) % 360,
                           side_length=size, shape=shape, renderable=emitting))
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


class NanoleafAdapter:
    """Direct controller adapter. HA routing belongs to the separate HA adapter.

    reviewed_panels is the private explicit emitting membership. verified_canvas
    must remain false until a real rotated layout AND installed-firmware bulk
    fixture confirm this transform/envelope. Synthetic tests cannot enable it.
    Neither observation nor discovery changes that gate or the allowed output set.
    """

    def __init__(self, config: AdapterConfig, *, transport: HTTPTransport, clock,
                 load_credential=None, store=None, lane=None, wait=time.sleep,
                 reviewed_panels=(), verified_canvas=False, is_current=lambda: True,
                 passive_allowed=True):
        if (config.adapter != "nanoleaf" or config.mode != "direct"
                or type(verified_canvas) is not bool or type(passive_allowed) is not bool
                or len(reviewed_panels) > 256 or len(set(reviewed_panels)) != len(reviewed_panels)
                or any(not _integer(pid, 0, 65535) for pid in reviewed_panels)):
            raise AdapterError("bad-request")
        self.config, self.clock = config, clock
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
        self._io_failures = 0
        self._state = self._state_observed = None

    def invalidate(self):
        """Controller cancels a generation/lease; never auto-resume queued work."""
        self._generation += 1
        self._job = None
        self._frame = None
        self._state = self._state_observed = None

    def _fence(self):
        generation = self._generation
        def current():
            try:
                return generation == self._generation and self._lease() is True and not self._obs.closing
            except Exception:
                return False
        return current

    def _accept(self, current, deadline):
        if not current() or self.clock().mono >= deadline:
            raise AdapterError("deadline-exceeded")

    def observe(self):
        return self._obs

    def truth(self, *, at=None):
        return connection_truth(self.config, self.observe(), at or self.clock())

    def capabilities(self, *, at=None):
        now = at or self.clock()
        # No independent whole-light colour command exists in the closed surface.
        colour = self._spatial_safe and self.read_layout(at=now).status == "ready"
        support = Support(on_off=self._obs.supported, colour=self._obs.supported and colour,
                          effects=self._obs.supported and self._effects_reason != "size-limit",
                          spatial=self._spatial_safe)
        return capabilities(self.config, self.truth(at=now), support,
                            self.read_layout(at=now).status == "ready",
                            self._effects is not None and self._effects.list_valid(now)
                            and self._effects_reason != "size-limit")

    def read_layout(self, *, at=None):
        if not self._passive and self.config.listed_only:
            result = Layout("unavailable", reason="listed-only")
        elif not self._obs.direct_paired:
            result = Layout("unavailable", reason="not-paired")
        elif self._layout_reason:
            result = Layout("unavailable", reason=self._layout_reason)
        elif self._layout:
            result = self._layout.read(at or self.clock())
        else:
            result = Layout("unavailable", reason="device-unreachable")
        return deepcopy(result)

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

    def read_frame(self):
        return dict(contract_version=3, light=self.config.light, frame=deepcopy(self._frame))

    def _revoke(self):
        self.invalidate()
        self._credential = None
        self._obs = replace(self._obs, direct_paired=False, direct_health=None)
        self._layout = self._effects = None
        self._selectors = {}
        self._spatial_safe = False

    def _request(self, method, resource, *, body=None, deadline, current,
                 credential=None, bulk=False, pairing=False, safe_off=False,
                 validate=lambda: None):
        allowed = {("GET", "/state"), ("GET", "/panelLayout"), ("GET", "/effects"),
                   ("GET", "/effects/select"), ("PUT", "/state"), ("PUT", "/effects")}
        if (method, resource) not in allowed and not (pairing and (method, resource) == ("POST", "/api/v1/new")):
            raise AdapterError("unsupported")
        mutation = method != "GET" and not pairing
        if (mutation or pairing) and self.config.listed_only:
            raise AdapterError("listed-only")
        failure = None
        try:
            def send(timeout):
                if mutation:
                    self._allow(safe_off=safe_off)
                    validate()
                return self._transport.request(method, resource, credential=credential,
                                               body=body, timeout=timeout, is_current=current)
            reply = self._lane.call(send, deadline=deadline, is_current=current, bulk=bulk)
        except AdapterError:
            raise
        except TransportFailure as error:
            failure = error.may_have_sent
        except Exception:
            failure = True
        # Raise outside the handler: raw transport exception/context and its URL
        # must not remain attached to the fixed public error.
        if failure is not None:
            self._lane.failed()
            if pairing and method == "POST" and failure:
                self._job = None  # creation may have acted; never mint again automatically
            if mutation and failure:
                self._quarantine()
                raise AdapterError("ambiguous-command")
            raise _IOFailure("device-unreachable")
        if not isinstance(reply, HTTPReply) or not _integer(reply.status, 100, 599):
            if pairing and method == "POST":
                self._job = None
            if mutation:
                self._quarantine()
            raise AdapterError("ambiguous-command" if mutation else "device-unreachable")
        if reply.status in (401, 403):
            if not pairing:
                self._revoke()
            raise AdapterError("not-paired")
        # A definite reply cannot make a command ambiguous, even if canceled or
        # late. It still cannot publish a frame or authorize another command.
        if not current() or self.clock().mono >= deadline:
            raise AdapterError("deadline-exceeded")
        if reply.status == 429 or reply.status >= 500:
            self._lane.failed(reply.retry_after)
            if pairing and method == "POST" and reply.status >= 500:
                self._job = None
            raise _DeferredRequest("device-unreachable")
        if reply.status not in (200, 201, 204):
            raise AdapterError("bad-request" if reply.status == 400 else "unsupported")
        self._lane.succeeded()
        self._io_failures = 0
        return _json(reply.body) if method == "GET" or pairing else None

    def _quarantine(self):
        self.invalidate()
        self._obs = replace(self._obs, ambiguous=True)

    def refresh(self, surface):
        """Scheduler poll; local refusal/throttle preserves the committed cache.

        Two consecutive real failed observations mark health offline; background
        failures never cancel playback. A fresh /state observation reconciles an
        uncertain write, recording actual on/brightness and clearing quarantine.
        Recovery only permits a new intent; it never schedules output itself.
        """
        if surface not in ("health", "layout", "effect-list", "current"):
            raise AdapterError("bad-request")
        if self.config.listed_only and not self._passive:
            return
        current, deadline = self._fence(), self.clock().mono + 3
        if not current():
            return
        try:
            if not self._loaded:
                try:
                    candidate = self._load() if self._load else None
                except Exception:
                    return  # retry a transient private-store read on the next poll
                self._loaded = True
                if isinstance(candidate, bytes) and re.fullmatch(rb"[A-Za-z0-9_-]{1,256}", candidate):
                    self._credential = candidate
            if self._credential is None:
                return
            if surface != "health" and not self._obs.direct_paired:
                return
            resource = {"health": "/state", "layout": "/panelLayout",
                        "effect-list": "/effects", "current": "/effects/select"}[surface]
            value = self._request("GET", resource, credential=self._credential,
                                  deadline=deadline, current=current)
            now = self.clock()
            now = Moment(_rounded(now.wall), now.mono)
            if surface == "health":
                self._validate_state(value)
                self._accept(current, deadline)
                self._state = (value["on"]["value"], value["brightness"]["value"])
                self._state_observed = now
                self._obs = replace(self._obs, direct_paired=True, direct_health=now.mono,
                                    checked_at=now.wall, supported=True, ambiguous=False)
            elif surface == "layout":
                if not isinstance(value, dict):
                    raise _InvalidLayout()
                geometry, path, safe = panel_layout(value.get("layout"), value.get("globalOrientation"))
                cache = LayoutCache(geometry, path, now)
                require_fits(cache.read(now).envelope(self.config.light))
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
                self._accept(current, deadline)
                self._effects, self._effects_reason, self._selectors = candidate, None, selectors
            elif self._effects is not None:
                candidate = self._current(self._effects, value, now)
                self._accept(current, deadline)
                self._effects = candidate
        except _InvalidLayout:
            self.invalidate()
            self._layout, self._layout_reason, self._spatial_safe = None, "invalid-layout", False
        except AdapterError as error:
            if isinstance(error, _DeferredRequest):
                if surface == "health":
                    self._obs = replace(self._obs, checked_at=_rounded(self.clock().wall))
                return  # definite throttle/server reply preserves successful observations
            if error.word == "deadline-exceeded":
                return  # lane busy or expired preflight: no device observation
            if isinstance(error, _IOFailure):
                self._io_failures += 1
                self._obs = replace(self._obs, checked_at=_rounded(self.clock().wall),
                                    direct_health=None if self._io_failures >= 2 else self._obs.direct_health)
            if surface == "health":
                self._obs = replace(self._obs, checked_at=_rounded(self.clock().wall),
                                    supported=False if error.word == "unsupported" else self._obs.supported)
            elif error.word == "size-limit" or error.word == "bad-request":
                if surface == "layout":
                    self.invalidate()
                    self._layout, self._spatial_safe = None, False
                    self._layout_reason = "size-limit" if error.word == "size-limit" else "invalid-layout"
                else:
                    self._effects, self._effects_reason, self._selectors = None, "size-limit", {}
            elif surface == "layout" and self._layout:
                self._layout = replace(self._layout, failed=True)
            elif surface != "layout" and self._effects:
                self._effects = replace(self._effects, failed=True)

    @staticmethod
    def _validate_state(value):
        if (not isinstance(value, dict) or not isinstance(value.get("on"), dict)
                or type(value["on"].get("value")) is not bool
                or not isinstance(value.get("brightness"), dict)
                or not _integer(value["brightness"].get("value"), 0, 100)):
            raise AdapterError("bad-request")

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

    def _allow(self, *, safe_off=False):
        obs, now = self._obs, self.clock()
        if safe_off and obs.ambiguous:
            # Safe repeat while quarantined, still subject to authorization,
            # listed-only, ownership, shutdown and the shared rate/deadline lane.
            obs = replace(obs, ambiguous=False, direct_health=now.mono)
        truth = connection_truth(self.config, obs, now)
        if truth.state != "ready":
            raise AdapterError(truth.connection["blocked"] or "device-unreachable")
        if not self._fence()():
            raise AdapterError("deadline-exceeded")

    def _publish(self, samples, settings, effect=None):
        sent = dict(at=_rounded(self.clock().wall), route="direct", **asdict(settings),
                    effect=asdict(effect) if effect else None, confirmation="response")
        if effect:
            sent["program"] = None
        public = [asdict(sample) for sample in samples]
        result = dict(sent=dict(sent, frame=revision(dict(sent=sent, samples=public))), samples=public)
        require_fits(dict(contract_version=3, light=self.config.light, frame=result))
        return result

    def _dispatch(self, commands, result, *, deadline, current=None, safe_off=False,
                  power_state=None, validate=lambda: None):
        current = current or self._fence()
        wrote = False
        try:
            for resource, body, bulk in commands:
                self._request("PUT", resource, body=body, credential=self._credential,
                              deadline=deadline, current=current, bulk=bulk,
                              safe_off=safe_off, validate=validate)
                wrote = True
        except AdapterError:
            if wrote:
                # A partial *definite* batch is not an uncertain command. Do
                # not publish it, invent quarantine, or cancel for a local busy
                # lane. Only an uncertain transport write quarantines above.
                self._frame = None
            self._state = self._state_observed = None
            raise
        self._accept(current, deadline)
        if power_state is not None:
            self._state, self._state_observed = power_state, self.clock()
        if safe_off:
            self._obs = replace(self._obs, ambiguous=False)
        self._frame = deepcopy(result)
        return deepcopy(result)

    def _power_commands(self, brightness):
        if (self._state == (True, brightness) and self._state_observed is not None
                and 0 <= self.clock().mono - self._state_observed.mono <= 30):
            return ()
        return (("/state", dict(on=dict(value=True), brightness=dict(value=brightness)), False),)

    def apply_colours(self, frame: ColourFrame):
        deadline = self.clock().mono + 3
        self._allow()
        current = self._fence()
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
                              power_state=(True, frame.settings.brightness), validate=validate)

    def play_effect(self, effect, settings: PlaySettings):
        deadline = self.clock().mono + 3
        self._allow()
        current = self._fence()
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
                              power_state=(True, settings.brightness), validate=validate)

    def set_power(self, on, *, colour=None, brightness=200, transition=2):
        deadline = self.clock().mono + 3
        self._allow(safe_off=on is False)
        if (type(on) is not bool or not _integer(brightness, 1, 254)
                or not _number(transition, 0, 3600) or colour is not None and not _colour(colour)):
            raise AdapterError("bad-request")
        body = dict(on=dict(value=on))
        if on:
            body["brightness"] = dict(value=max(1, round(brightness / 254 * 100)), duration=round(transition))
        # The closed Nanoleaf state surface is power/brightness only. The shared
        # colour argument is validated, but only verified bulk frames set colour.
        state = ((True, body["brightness"]["value"]) if on
                 else (False, self._state[1] if self._state else None))
        self._dispatch((("/state", body, False),), None, deadline=deadline,
                       safe_off=on is False, power_state=state)

    def pairing_status(self):
        return self._obs.direct_paired

    def pairing_start(self):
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
            self._job = (now + 30, float("-inf"), self._fence())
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
            value = self._request("POST", "/api/v1/new", deadline=deadline, current=current, pairing=True)
            if (not isinstance(value, dict) or value.keys() != {"auth_token"}
                    or not isinstance(value["auth_token"], str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", value["auth_token"])):
                self._job = None
                return
            candidate = value["auth_token"].encode("ascii")
            minted = True
            state = self._request("GET", "/state", credential=candidate,
                                  deadline=deadline, current=current, pairing=True)
            self._validate_state(state)
            if current() and self._store(self.config.credential_owner, candidate,
                                         deadline=deadline, is_current=current) is True and current():
                self._credential, self._loaded = candidate, True
                now = self.clock()
                self._state = (state["on"]["value"], state["brightness"]["value"])
                self._state_observed = now
                self._obs = replace(self._obs, direct_paired=True, direct_health=now.mono,
                                    checked_at=_rounded(now.wall), ambiguous=False)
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
