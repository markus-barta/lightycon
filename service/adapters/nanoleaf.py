"""Nanoleaf OpenAPI v1 adapter; no discovery, sockets, files or import-time I/O.

Inject a private HTTP transport and credential callbacks. The transport maps the
closed relative resources below to its reviewed controller, inserts credentials
without logging URLs, bounds reads to MAX_RAW_BYTES and honors timeout/fences.
Only an explicitly verified Canvas fixture enables temporary per-panel output.
The scheduler calls refresh()/pairing_tick(); all public projections are passive.

Controller integration must pass received_at (monotonic complete-request receipt)
to controls, carry AdapterError.dispatch / dispatch_status() into its operation
accounting, and cancel queued frames/retries/looks via cancel_pending. Every
transport callback must honor is_current. tick() is externally scheduled even
while stopped/offline; no background thread or alternate route is started here.
The controller retains quarantine_status() across lifecycle/route changes and
passes it as restore_quarantine on reconstruction; a restart is never evidence.
See reconcile() for the additional private ordering and bulk-evidence providers.
"""

import colorsys
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from functools import wraps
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
    # Private transport attestation: complete response from the bound controller,
    # never a proxy/intermediary. Status alone is deliberately insufficient.
    controller_response: bool = False
    warnings: tuple = field(default=(), repr=False)


@dataclass(frozen=True)
class DispatchReport:
    """Adapter/controller extension; never part of a public wire envelope."""
    outcome: str = "not-sent"
    cancelled: bool = False
    # Monotonic ordinal and outcome for each attempted component. No payloads.
    components: tuple = ()
    epoch: int | None = None


@dataclass(frozen=True)
class QuarantineEpoch:
    number: int
    through: int
    kinds: frozenset
    outputs: frozenset
    binding: tuple = field(repr=False)


def _control(method):
    """Carry complete-receipt time and explicit outcome across every refusal."""
    @wraps(method)
    def run(self, *args, received_at=None, **kwargs):
        receipt = self.clock().mono if received_at is None else received_at
        operation = dict(components=[], kinds=set(), cancelled=False, generation=self._generation)
        try:
            if self.config.listed_only:
                raise AdapterError("listed-only")
            if not _number(receipt, 0, self.clock().mono):
                raise AdapterError("bad-request")
            if method.__name__ == "set_power":
                self.invalidate()
                operation["cancelled"] = True
                operation["generation"] = self._generation
            finish_current = self._fence()
            self._accept(finish_current, receipt + 3)
            result = method(self, *args, deadline=receipt + 3, operation=operation, **kwargs)
            self._accept(finish_current, receipt + 3)
            return result
        except AdapterError as error:
            if error.word == "deadline-exceeded" and any(state == "accepted" for _, state in operation["components"]):
                self.invalidate()
            error.dispatch = self._report(operation)
            raise
        finally:
            with self._lock:
                self._dispatch_report = self._report(operation)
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


# These closed v1 endpoints document no non-fatal warning identifiers. Keep the
# allowlist empty until a documented identifier/code pair receives review.
_WARNING_CODES = {}
_UNKNOWN_WARNING = "nanoleaf-warning-unknown"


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

    def call(self, operation, *, deadline, is_current, bulk=False, observation=False,
             write=False):
        if observation:
            self._observation_waiting.set()
        elif write and self._observation_waiting.is_set():
            raise AdapterError("deadline-exceeded")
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
            if observation:
                self._observation_waiting.clear()
            # A write cannot monopolise the physical permit for a whole request
            # deadline. Lost replies still quarantine; this is no retry license.
            return operation(min(1, deadline - now) if write else deadline - now)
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
                 passive_allowed=True, orientation_confirmed=False,
                 cancel_pending=lambda generation, epoch: None,
                 bulk_reconciler=None, warning_sink=lambda code: None,
                 restore_quarantine=None):
        if (config.adapter != "nanoleaf" or config.mode != "direct"
                or type(verified_canvas) is not bool or type(passive_allowed) is not bool
                or type(orientation_confirmed) is not bool
                or restore_quarantine is not None and not isinstance(restore_quarantine, QuarantineEpoch)
                or len(reviewed_panels) > 256 or len(set(reviewed_panels)) != len(reviewed_panels)
                or any(not _integer(pid, 0, 65535) for pid in reviewed_panels)):
            raise AdapterError("bad-request")
        self.config, self.clock = config, clock
        self._lock = threading.RLock()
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
        self._dispatch_report = DispatchReport()
        self._ordinal = self._epoch_number = 0
        self._epoch = self._reconciled = None
        self._attempted = {}
        if restore_quarantine is not None:
            if (restore_quarantine.outputs != self._reviewed
                    or not _integer(restore_quarantine.number, 1, 2**63 - 1)
                    or not _integer(restore_quarantine.through, 1, 2**63 - 1)
                    or not restore_quarantine.kinds
                    or not restore_quarantine.kinds <= {"power", "effect", "bulk"}):
                raise AdapterError("bad-request")
            self._epoch = restore_quarantine
            self._epoch_number, self._ordinal = restore_quarantine.number, restore_quarantine.through
            self._obs = replace(self._obs, ambiguous=True)

    def _binding(self):
        return self.config, self._obs.selected, self._reviewed

    @_snapshot
    def dispatch_status(self):
        return self._dispatch_report

    @_snapshot
    def quarantine_status(self):
        """Private lifecycle handoff; the controller owns durable preservation."""
        return self._epoch

    def _report(self, operation):
        components = tuple(operation["components"])
        states = [item[1] for item in components]
        outcome = ("uncertain" if "uncertain" in states else
                   "accepted" if states and len(states) == operation.get("expected")
                   and all(s == "accepted" for s in states) else
                   "known-partial-result" if "accepted" in states else
                   "definitely-rejected" if "definitely-rejected" in states else "not-sent")
        cancelled = operation["cancelled"] or operation.get("generation", self._generation) != self._generation
        return DispatchReport(outcome, cancelled, components,
                              operation.get("epoch", self._epoch.number if self._epoch else None))

    def invalidate(self):
        """Controller cancels a generation/lease; never auto-resume queued work."""
        with self._lock:
            self._generation += 1
            self._job = None
            self._frame = None
            self._state = self._state_observed = None
            generation = self._generation
            epoch = self._epoch.number if self._epoch else None
        # Controller hook is bounded, local cancellation only; no transport I/O.
        try:
            self._cancel_pending(generation, epoch)
        except Exception:
            pass  # the generation fence remains authoritative; no raw diagnostics

    def _fence(self):
        with self._lock:
            generation, binding = self._generation, self._binding()
        def current():
            try:
                with self._lock:
                    return (generation == self._generation and binding == self._binding()
                            and self._obs.selected == "direct" and self._lease() is True
                            and not self._obs.closing)
            except Exception:
                return False
        return current

    def _accept(self, current, deadline):
        if not current() or self.clock().mono >= deadline:
            raise AdapterError("deadline-exceeded")

    @_snapshot
    def observe(self):
        return self._obs

    @_snapshot
    def truth(self, *, at=None):
        return connection_truth(self.config, self.observe(), at or self.clock())

    @_snapshot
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
                            checked_at=_rounded(self.clock().wall))
        self._layout = self._effects = None
        self._selectors = {}
        self._spatial_safe = False

    def _request(self, method, resource, *, body=None, deadline, current,
                 credential=None, bulk=False, pairing=False,
                 validate=lambda: None, operation=None):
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
                    validate()
                    self._ordinal += 1
                    component = len(operation["components"])
                    operation["components"].append((self._ordinal, "uncertain"))
                    operation["kinds"].add(kind)
                else:
                    component = None
            # The permit spans outcome classification as well as bounded I/O.
            # No next writer can slip between an uncertain reply and quarantine.
            return self._exchange(method, resource, credential=credential, body=body,
                                  timeout=timeout, current=current, deadline=deadline,
                                  pairing=pairing, mutation=mutation,
                                  operation=operation, component=component)
        return self._lane.call(send, deadline=deadline, is_current=current, bulk=bulk,
                               observation=method == "GET", write=mutation)

    def _exchange(self, method, resource, *, credential, body, timeout, current,
                  deadline, pairing, mutation, operation, component):
        failure = None
        try:
            reply = self._transport.request(method, resource, credential=credential,
                                            body=body, timeout=timeout,
                                            is_current=lambda: current() and self.clock().mono < deadline)
        except AdapterError:
            # Transport AdapterError is ONLY a proven refusal before any I/O.
            if component is not None:
                ordinal = operation["components"][component][0]
                operation["components"][component] = (ordinal, "not-sent")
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
                    self._quarantine(operation)
                    raise AdapterError(self.truth().connection["blocked"] or "ambiguous-command")
            raise _IOFailure("device-unreachable")
        valid = (isinstance(reply, HTTPReply) and _integer(reply.status, 100, 599)
                 and reply.controller_response is True and isinstance(reply.body, bytes)
                 and (not mutation or len(reply.body) <= MAX_RAW_BYTES))
        if mutation:
            # OpenAPI v1 state/select/display writes acknowledge with empty 204.
            # Known controller 400/401/403/404 replies reject these endpoints.
            # A 2xx with junk, generic 429/5xx or intermediary is not an outcome.
            accepted = valid and reply.status == 204 and reply.body == b""
            rejected = valid and reply.status in (400, 401, 403, 404) and reply.body == b""
            outcome = "accepted" if accepted else "definitely-rejected" if rejected else "uncertain"
            ordinal = operation["components"][component][0]
            operation["components"][component] = (ordinal, outcome)
            if outcome == "uncertain":
                self._lane.failed(reply.retry_after if valid else None)
                self._quarantine(operation)
                raise AdapterError(self.truth().connection["blocked"] or "ambiguous-command")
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

    def _quarantine(self, operation):
        with self._lock:
            self._epoch_number += 1
            kinds = operation["kinds"] | (self._epoch.kinds if self._epoch else set())
            self._epoch = QuarantineEpoch(self._epoch_number, self._ordinal, frozenset(kinds),
                                          self._reviewed, self._binding())
            self._obs = replace(self._obs, ambiguous=True)
            operation["epoch"] = self._epoch.number
            operation["cancelled"] = True
            self.invalidate()

    def reconcile(self):
        """Scheduler-only recovery, independent of the cancelled playback fence.

        The private transport's reconciliation_barrier(through, ...) must prove
        ALL writes through that ordinal can no longer act after subsequent reads.
        HTTP request serialization or a timeout is not such proof. Absent proof,
        stay quarantined. No undocumented device endpoint is invented here.
        """
        with self._lock:
            epoch, credential = self._epoch, self._credential
        if epoch is None or credential is None or self.config.listed_only and not self._passive:
            return
        def current():
            with self._lock:
                return (self._epoch is epoch and self._binding() == epoch.binding
                        and self._obs.selected == "direct" and not self._obs.closing
                        and self._lease() is True)
        deadline = self.clock().mono + 3
        barrier = getattr(self._transport, "reconciliation_barrier", None)
        if barrier is None or not current():
            return
        try:
            ordered = self._lane.call(
                lambda timeout: barrier(epoch.through, timeout=timeout, is_current=current),
                deadline=deadline, is_current=current, observation=True)
            if ordered is not True:
                return
            state = self._request("GET", "/state", credential=credential, deadline=deadline, current=current)
            normalized = self._validate_state(state)
            effect = self._request("GET", "/effects/select", credential=credential,
                                   deadline=deadline, current=current)
            if (not valid_text(effect, byte_limit=96)
                    or effect.startswith("*") and effect not in ("*Solid*", "*Static*")):
                return
            # Whole-controller state NEVER reports the individual panel pixels.
            # Only an installed-firmware-specific completion/observation provider
            # can supply complete normalized samples. No default provider exists.
            samples = ()
            if "bulk" in epoch.kinds:
                if self._bulk_reconciler is None:
                    return
                samples = self._lane.call(
                    lambda timeout: self._bulk_reconciler(epoch, timeout=timeout, is_current=current),
                    deadline=deadline, is_current=current, observation=True)
                if (not isinstance(samples, tuple) or len(samples) != len(epoch.outputs)
                        or any(not isinstance(s, Sample) or not _colour(s.colour) for s in samples)
                        or {s.point for s in samples} != {f"panel:{pid}" for pid in epoch.outputs}):
                    return
            now = self.clock()
            with self._lock:
                self._accept(current, deadline)
                self._state, self._state_observed = normalized[:2], now
                ref = None if effect in ("*Solid*", "*Static*") else self._effect(effect)
                self._reconciled = dict(state=normalized, current=EffectCurrent("all", ref), samples=deepcopy(samples))
                if self._effects:
                    self._effects = self._current(self._effects, effect, now)
                self._obs = replace(self._obs, ambiguous=False, direct_paired=True,
                                    direct_health=now.mono, checked_at=_rounded(now.wall))
                self._attempted.update(health=now.mono, current=now.mono)
                self._epoch = None
                # No frame receipt, replay, fallback or automatic resume.
        except AdapterError as error:
            if error.word == "not-paired":
                return
        except Exception:
            pass  # no raw transport, callback or device data reaches diagnostics

    def refresh(self, surface):
        """Scheduler poll; local refusal/throttle preserves the committed cache.

        Local scheduling refusals preserve observations. Actual failures affect
        their own surface; definitive unavailability cancels local output at once.
        Quarantine recovery uses a separate epoch and complete ordered evidence.
        """
        if surface == "reconcile":
            self.reconcile()
            return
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
                with self._lock:
                    self._accept(current, deadline)
                    self._loaded = True
                    if isinstance(candidate, bytes) and re.fullmatch(rb"[A-Za-z0-9_-]{1,256}", candidate):
                        self._credential = candidate
            if self._credential is None:
                return
            if surface == "health" and self._epoch is not None:
                self.reconcile()
                return
            if surface != "health" and not self._obs.direct_paired:
                return
            resource = {"health": "/state", "layout": "/panelLayout",
                        "effect-list": "/effects", "current": "/effects/select"}[surface]
            self._attempted[surface] = self.clock().mono
            value = self._request("GET", resource, credential=self._credential,
                                  deadline=deadline, current=current)
            now = self.clock()
            now = Moment(_rounded(now.wall), now.mono)
            if surface == "health":
                state = self._validate_state(value)
                with self._lock:
                    self._accept(current, deadline)
                    self._state, self._state_observed = state[:2], now
                    self._obs = replace(self._obs, direct_paired=True, direct_health=now.mono,
                                        checked_at=now.wall, supported=True)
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
                    self._effects, self._effects_reason, self._selectors = candidate, None, selectors
            elif self._effects is not None:
                candidate = self._current(self._effects, value, now)
                with self._lock:
                    self._accept(current, deadline)
                    self._effects = candidate
        except _InvalidLayout:
            with self._lock:
                if current():
                    self.invalidate()
                    self._layout, self._layout_reason, self._spatial_safe = None, "invalid-layout", False
        except AdapterError as error:
            with self._lock:
                if not current():
                    return
                if error.word == "deadline-exceeded":
                    return  # skipped, with no fabricated attempt/failure/success timestamp
                if isinstance(error, _DeferredRequest):
                    if surface == "health":
                        self._obs = replace(self._obs, checked_at=_rounded(self.clock().wall))
                    elif surface == "layout" and self._layout:
                        self._layout = replace(self._layout, failed=True)
                    elif self._effects:
                        self._effects = replace(self._effects, failed=True)
                    return
                if surface == "health":
                    self.invalidate()
                    self._obs = replace(self._obs, direct_health=None, checked_at=_rounded(self.clock().wall),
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

    def tick(self):
        """External scheduler drives this while stopped/offline as well as running.

        Routine polls have a five-second floor. Deadlines/backoff remain shared;
        explicit refresh is reserved for invalidation and deterministic fixtures.
        """
        now = self.clock().mono
        if self._epoch is not None:
            if now - self._attempted.get("reconcile", float("-inf")) >= 5:
                self._attempted["reconcile"] = now
                self.refresh("health")  # also loads preserved private authority after restart
            return
        # With scheduler entry <=1s apart and bounded 3s I/O, leave four
        # seconds of margin inside the 10s/300s observation intervals.
        for surface, interval in (("health", 6), ("current", 6),
                                  ("layout", 296), ("effect-list", 296)):
            now = self.clock().mono
            if now - self._attempted.get(surface, float("-inf")) >= interval:
                self.refresh(surface)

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

    def _publish(self, samples, settings, effect=None):
        sent = dict(at=_rounded(self.clock().wall), route="direct", **asdict(settings),
                    effect=asdict(effect) if effect else None, confirmation="response")
        if effect:
            sent["program"] = None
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
            self._frame = deepcopy(result)
        return deepcopy(result)

    def _power_commands(self, brightness):
        if (self._state == (True, brightness) and self._state_observed is not None
                and 0 <= self.clock().mono - self._state_observed.mono <= 30):
            return ()
        return (("/state", dict(on=dict(value=True), brightness=dict(value=brightness)), False),)

    @_control
    def apply_colours(self, frame: ColourFrame, *, deadline, operation):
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
                              operation=operation, power_state=(True, settings.brightness), validate=validate)

    @_control
    def set_power(self, on, *, colour=None, brightness=200, transition=2, deadline, operation):
        self._allow()
        if (type(on) is not bool or not _integer(brightness, 1, 254)
                or not _number(transition, 0, 3600) or colour is not None and not _colour(colour)):
            raise AdapterError("bad-request")
        if on and colour is not None:
            # No verified whole-controller colour function is enabled. Never
            # acknowledge a requested default colour while silently discarding it.
            raise AdapterError("unsupported")
        body = dict(on=dict(value=on))
        if on:
            body["brightness"] = dict(value=max(1, round(brightness / 254 * 100)), duration=round(transition))
        # The closed Nanoleaf state surface is power/brightness only. The shared
        # colour argument is validated, but only verified bulk frames set colour.
        state = ((True, body["brightness"]["value"]) if on
                 else (False, self._state[1] if self._state else None))
        self._dispatch((("/state", body, False),), None, deadline=deadline,
                       operation=operation, power_state=state)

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
                with self._lock:
                    self._accept(current, deadline)
                    self._credential, self._loaded = candidate, True
                    now = self.clock()
                    self._state = (state["on"]["value"], state["brightness"]["value"])
                    self._state_observed = now
                    self._obs = replace(self._obs, direct_paired=True, direct_health=now.mono,
                                        checked_at=_rounded(now.wall))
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
