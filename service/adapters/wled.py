"""Guarded WLED JSON adapter; importing/constructing it performs no I/O.

Inject a reviewed controller request callable, a monotonic clock and explicit
segment IDs. No discovery, credentials, config reads or persistent writes exist.
The callable must disable redirects/debug logging and honor deadline/is_current
at the actual socket handoff. Share one WledTransport per physical controller.

WLED individual-colour semantics differ between firmware versions. Simple 1D
0.15.3 mappings are derived from that release's Segment::setPixelColor. Other
firmware/2D mappings need pinned, sanitized WireEvidence, including the complete
geometry hash and each wire index's physical expansion. Evidence is not inferred
from a version string or an apparent rectangular matrix. Unknown maps refuse.
"""

from contextlib import contextmanager
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
import colorsys
import json
import math
import re
import threading
import time

from .base import (
    AdapterConfig, AdapterError, ColourFrame, EffectCurrent, EffectRef, Effects,
    EffectsCache, Layout, LayoutCache, MAX_FRAME_SAMPLES, MAX_LAYOUT_POINTS,
    MAX_RAW_BYTES, Moment, PairingReply, PlaySettings, RouteObservation, Support,
    canonical_bytes, capabilities, connection_truth, fresh, require_fits, revision,
)


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def _number(value, low, high):
    return type(value) in (int, float) and math.isfinite(value) and low <= value <= high


def _need(condition, word="bad-request"):
    if not condition:
        raise AdapterError(word)


def _colour(value):
    return isinstance(value, dict) and (
        value.keys() == {"ct"} and _integer(value["ct"], 153, 500)
        or value.keys() == {"hue", "sat"} and _number(value["hue"], 0, 359.9999)
        and _number(value["sat"], 0, 100) and round(value["hue"], 1) == value["hue"]
        and round(value["sat"], 4) == value["sat"])


def _settings(value):
    _need(isinstance(value, PlaySettings) and isinstance(value.program, str)
          and re.fullmatch(r"[a-z0-9-]{1,24}", value.program)
          and _integer(value.brightness, 1, 100) and _integer(value.round, 2, 3600)
          and _integer(value.offset, 0, 359) and _integer(value.transition, 0, 100)
          and value.plays in ("loop", "pingpong") and value.direction in ("forward", "reverse"))


def colour_rgb(value):
    """Inherited xy-srgb-d65-v1 endpoint conversion, full intensity RGB bytes.

    Brightness is transmitted once as WLED master brightness, never baked into
    RGB. This converts evaluated samples, and is not another scene evaluator.
    """
    _need(_colour(value))
    if "hue" in value:
        rgb = colorsys.hsv_to_rgb(value["hue"] / 360, value["sat"] / 100, 1)
    else:
        t = 1000000 / value["ct"]
        x = (-.2661239e9 / t**3 - .2343580e6 / t**2 + .8776956e3 / t + .179910
             if t <= 4000 else -3.0258469e9 / t**3 + 2.1070379e6 / t**2 + .2226347e3 / t + .240390)
        if t <= 2222:
            y = -1.1063814*x**3 - 1.34811020*x*x + 2.18555832*x - .20219683
        elif t <= 4000:
            y = -.9549476*x**3 - 1.37418593*x*x + 2.09137015*x - .16748867
        else:
            y = 3.0817580*x**3 - 5.87338670*x*x + 3.75112997*x - .37001483
        xyz = (x/y, 1, (1-x-y)/y)
        # Numerical inverse of the contract's pinned RGB->XYZ matrix.
        inverse = ((3.2404548360214087, -1.5371388501025751, -.4985315468684809),
                   (-.9692663898756537, 1.876010928842491, .04155608234667354),
                   (.05564341960421366, -.20402585426769818, 1.0572251624579287))
        linear = [max(0, sum(a*b for a, b in zip(row, xyz))) for row in inverse]
        scale = max(1, *linear)
        rgb = [12.92*(c/scale) if c/scale <= .0031308 else 1.055*(c/scale)**(1/2.4)-.055
               for c in linear]
    return tuple(round(c*255) for c in rgb)


class WledThrottle(Exception):
    """Transport signal; never attach headers, body or raw exception text."""

    def __init__(self, retry_after=None):
        self.retry_after = retry_after
        super().__init__("throttled")


class WledMissingMap(Exception):
    """Binding-confirmed HTTP 404 for an allowlisted LED-map file only."""

    def __init__(self):
        super().__init__("map-absent")


def validate_state(body, segment_ids, owned_freezes=()):
    """Closed recursive write allowlist, called again at transport handoff.

    No arbitrary caller object can become a WLED command. Runtime brightness,
    one-shot transition, explicit segment power/colour/fx/freeze/individual data
    are the entire surface. In particular geometry/playlist/preset/live keys
    cannot be smuggled into a nested object or a colour array.
    """
    _need(isinstance(body, dict) and bool(body)
          and body.keys() <= {"on", "bri", "tt", "seg"})
    if "on" in body:
        _need(type(body["on"]) is bool)
    if "bri" in body:
        _need(_integer(body["bri"], 1, 255))
    if "tt" in body:
        _need(_integer(body["tt"], 0, 36000))
    segments = body.get("seg")
    _need(isinstance(segments, list) and 1 <= len(segments) <= 256)
    seen = set()
    for seg in segments:
        _need(isinstance(seg, dict) and seg.keys() <= {"id", "on", "bri", "fx", "col", "frz", "i"})
        sid = seg.get("id")
        _need(_integer(sid, 0, 255) and sid in segment_ids and sid not in seen and len(seg) > 1)
        seen.add(sid)
        for key in ("on", "frz"):
            if key in seg:
                _need(type(seg[key]) is bool)
        if "frz" in seg:
            # Only individual-colour writes may create a freeze. Only a freeze
            # this adapter owns may be explicitly released.
            _need(seg["frz"] is False and sid in owned_freezes)
        if "bri" in seg:
            _need(_integer(seg["bri"], 1, 255))
        if "fx" in seg:
            _need(_integer(seg["fx"], 0, 65535))
        _need("i" not in seg or not seg.keys() & {"col", "fx", "frz"})
        _need("col" not in seg or "fx" not in seg or seg["fx"] == 0)
        if "col" in seg:
            value = seg["col"]
            _need(isinstance(value, list) and len(value) == 1 and isinstance(value[0], list)
                  and len(value[0]) == 3 and all(_integer(v, 0, 255) for v in value[0]))
        if "i" in seg:
            value = seg["i"]
            _need(isinstance(value, list) and len(value) > 0 and len(value) % 2 == 0)
            indices = value[::2]
            _need(all(_integer(i, 0, 65534) for i in indices) and len(set(indices)) == len(indices)
                  and all(isinstance(c, str) and re.fullmatch(r"[0-9A-F]{6}", c) for c in value[1::2]))
    # Master power/brightness affect the whole controller. Never use them for
    # an incomplete binding; the adapter also verifies all active membership.
    _need(seen == set(segment_ids))


def _decode(value):
    def pairs(items):
        result = {}
        for key, val in items:
            _need(key not in result)
            result[key] = val
        return result
    def invalid(_):
        raise AdapterError("bad-request")
    if isinstance(value, (bytes, str)):
        _need(len(value.encode("utf-8") if isinstance(value, str) else value) <= MAX_RAW_BYTES, "size-limit")
        value = json.loads(value, object_pairs_hook=pairs, parse_constant=invalid)
    # Validate injected parsed objects too, with no raw values in diagnostics.
    _need(len(canonical_bytes(value)) <= MAX_RAW_BYTES, "size-limit")
    return deepcopy(value)


class WledTransport:
    """One controller's closed HTTP surface, serialized budget and backoff.

    request(method,path,body,deadline=...,is_current=...) returns parsed JSON or
    bounded UTF-8 bytes. Endpoint/HTTP authority lives inside that injected
    binding. No request path, response or exception is logged/captured here.
    """

    def __init__(self, request, *, clock=None, wait=None, max_write_bytes=10000):
        _need(callable(request) and _integer(max_write_bytes, 256, 131072))
        self._request = request
        self.clock = clock or (lambda: Moment(time.time(), time.monotonic()))
        self._wait = wait or time.sleep
        self.max_write_bytes = max_write_bytes
        self._lock = threading.Lock()
        self._owner = None
        self._next_http = self._next_bulk = self._retry_at = 0
        self._failures = 0

    @contextmanager
    def operation(self):
        # A whole logical batch owns the lane, including guard/preparation.
        if not self._lock.acquire(blocking=False):
            raise AdapterError("device-unreachable")
        self._owner = threading.get_ident()
        try:
            yield
        finally:
            self._owner = None
            self._lock.release()

    def call(self, method, path, body=None, *, deadline, is_current,
             segment_ids=(), owned_freezes=(), before_send=None):
        read = method == "GET" and body is None and (
            path in ("/json/info", "/json/state", "/json/eff")
            or re.fullmatch(r"/ledmap(?:[1-9][0-9]{0,2})?\.json", path))
        write = method == "POST" and path == "/json/state"
        _need(read or write, "unsupported")
        if write:
            validate_state(body, segment_ids, owned_freezes)
            _need(len(canonical_bytes(body)) <= self.max_write_bytes, "size-limit")
        _need(self._owner == threading.get_ident(), "device-unreachable")
        bulk = write and any("i" in s for s in body["seg"])
        _need(is_current(), "stale")
        now = self.clock().mono
        _need(now >= self._retry_at, "device-unreachable")
        due = max(now, self._next_http, self._next_bulk if bulk else 0)
        _need(due < deadline, "deadline-exceeded")
        if due > now:
            self._wait(due-now)
        _need(self.clock().mono < deadline, "deadline-exceeded")
        _need(is_current(), "stale")
        if before_send is not None:
            before_send()
        now = self.clock().mono
        self._next_http = now + .5
        if bulk:
            self._next_bulk = now + 1
        try:
            value = self._request(method, path, deepcopy(body), deadline=deadline, is_current=is_current)
            result = _decode(value)
        except WledMissingMap:
            if read and path.startswith("/ledmap"):
                raise WledMissingMap() from None
            raise AdapterError("ambiguous-command" if write else "device-unreachable") from None
        except WledThrottle as error:
            self._failures += 1
            delay = error.retry_after
            if not _number(delay, 0, 60):
                delay = (1, 2, 4, 8, 16, 30)[min(self._failures-1, 5)]
            self._retry_at = self.clock().mono + delay
            raise AdapterError("device-unreachable") from None
        except Exception:
            # A POST error (including timeout/parse failure) may have acted.
            raise AdapterError("ambiguous-command" if write else "device-unreachable") from None
        _need(is_current(), "ambiguous-command" if write else "stale")
        _need(self.clock().mono < deadline, "ambiguous-command" if write else "deadline-exceeded")
        self._failures = 0
        if write:
            _need(isinstance(result, dict) and result.get("success") is True, "ambiguous-command")
        return result


@dataclass(frozen=True)
class WireEvidence:
    """Private reviewed firmware fixture; never a public projection.

    geometry_revision hashes the exact published geometry (including active
    map). expansion entries are (segment_id, wire_index, physical_addresses).
    Distinct entries must be disjoint; multiple entries can cover one canonical
    sample. This is especially necessary for 2D grouping/mirror combinations.
    """
    firmware: str
    geometry_revision: str
    expansion: tuple[tuple[int, int, tuple[int, ...]], ...]
    # Optional reviewed device-generated mapping when no LED-map file exists.
    # Still pinned by firmware, exact dimensions and geometry_revision.
    device_matrix: tuple[int, ...] | None = None


class _LayoutFailure(Exception):
    def __init__(self, reason):
        self.reason = reason


def _layout_need(condition, reason="invalid-layout"):
    if not condition:
        raise _LayoutFailure(reason)


def _segments(state, ids, count, matrix=None):
    raw = state.get("seg")
    _layout_need(isinstance(raw, list) and 1 <= len(raw) <= 256)
    by_id, seen = {}, set()
    for item in raw:
        _layout_need(isinstance(item, dict) and _integer(item.get("id"), 0, 255))
        sid = item["id"]
        _layout_need(sid not in seen)
        seen.add(sid)
        # Inactive entries are accepted only with explicit start==stop.
        _layout_need(_integer(item.get("start"), 0, 65534)
                     and _integer(item.get("stop"), 0, 65535))
        if item["start"] == item["stop"]:
            continue
        by_id[sid] = item
    _layout_need(set(by_id) == set(ids))
    result = []
    for sid in ids:
        raw = by_id[sid]
        seg = dict(id=sid)
        for public, native, low, high, default in (
            ("start", "start", 0, 65534, None), ("stop", "stop", 1, 65535, None),
            ("start_y", "startY", 0, 4095, 0), ("stop_y", "stopY", 1, 4096, 1),
            ("grouping", "grp", 1, 65535, None), ("spacing", "spc", 0, 65535, None),
            ("offset", "of", 0, 65535, None)):
            if matrix is not None and native in ("startY", "stopY"):
                default = None
            value = raw.get(native, default)
            _layout_need(_integer(value, low, high))
            seg[public] = value
        for public, native in (("reverse", "rev"), ("mirror", "mi"), ("reverse_y", "rY"),
                               ("mirror_y", "mY"), ("transpose", "tp")):
            value = raw.get(native, None if matrix is not None or native in ("rev", "mi") else False)
            _layout_need(type(value) is bool)
            seg[public] = value
        _layout_need(seg["start"] < seg["stop"] <= count)
        if matrix:
            _layout_need(seg["stop"] <= matrix["width"] and seg["start_y"] < seg["stop_y"] <= matrix["height"])
        else:
            _layout_need(seg["start_y"] == 0 and seg["stop_y"] == 1
                         and not any(seg[k] for k in ("reverse_y", "mirror_y", "transpose")))
        result.append(seg)
    return result


def _contract_samples(segments, matrix):
    """Contract destination expansion, kept distinct from firmware indices."""
    points, outputs, membership = [], {}, set()
    aspect = 1 if matrix is None or min(matrix["width"], matrix["height"]) == 1 else round(matrix["width"]/matrix["height"], 4)
    _layout_need(.0001 <= aspect <= 65535)
    for seg in segments:
        start, stop, sid = seg["start"], seg["stop"], seg["id"]
        if matrix is None:
            length = stop-start
            destinations = [start + (length-1-t if seg["reverse"] else t)
                            for a in range(length) for t in ((a+seg["offset"]) % length,)]
            coords = None
            physical_members = set(range(start, stop))
        else:
            w, h = stop-start, seg["stop_y"]-seg["start_y"]
            tw, th = (h, w) if seg["transpose"] else (w, h)
            cells = []
            for y in range(th):
                for x in range(tw):
                    x1 = tw-1-x if seg["reverse"] else x
                    y1 = th-1-y if seg["reverse_y"] else y
                    if seg["transpose"]:
                        x1, y1 = y1, x1
                    cells.append((start+x1, seg["start_y"]+y1))
            offset = seg["offset"] % len(cells)
            cells = cells[offset:] + cells[:offset]
            # Skip gaps before grouping; the installed-firmware evidence must
            # prove that its command expansion has exactly this same meaning.
            occupied = [(matrix["map"][y*matrix["width"]+x], (x, y)) for x, y in cells
                        if matrix["map"][y*matrix["width"]+x] != -1]
            destinations, coords = [a for a, _ in occupied], [xy for _, xy in occupied]
            physical_members = set(destinations)
            _layout_need(not seg["mirror_y"], "not-supported")
        _layout_need(not membership.intersection(physical_members))
        membership.update(physical_members)
        _layout_need(bool(destinations))
        stride = seg["grouping"] + seg["spacing"]
        groups = [destinations[j:j+seg["grouping"]] for j in range(0, len(destinations), stride)]
        n = len(groups)
        m = (n+1)//2 if seg["mirror"] else n
        _layout_need(len(points)+m <= min(MAX_LAYOUT_POINTS, MAX_FRAME_SAMPLES), "size-limit")
        for k in range(m):
            group = groups[k] + (groups[n-1-k] if seg["mirror"] and n-1-k != k else [])
            pid = f"seg:{sid}:{k}"
            outputs[pid] = frozenset(group)
            _layout_need(len(group) == len(outputs[pid]))
            if matrix is None:
                x, y, position = k/(m-1) if m > 1 else .5, .5, k/m
            else:
                # The representative is the first emitting cell of the
                # canonical group in the transformed traversal, not wire rank.
                cx, cy = coords[k*stride]
                x = cx/(matrix["width"]-1) if matrix["width"] > 1 else .5
                y = cy/(matrix["height"]-1) if matrix["height"] > 1 else .5
                position = math.atan2((x-.5)*aspect, -(y-.5))/(2*math.pi) % 1 if (x, y) != (.5, .5) else 0
            points.append(dict(id=pid, x=round(x, 4), y=round(y, 4),
                               position=round(position, 4) % 1, placed="device"))
    points.sort(key=lambda p: (p["position"], *map(int, p["id"].split(":")[1:])))
    return dict(rule="strip-v1" if matrix is None else "clockwise-v1",
                coordinate_space="normalized-device", aspect=aspect, points=points), outputs


def _wire_plan(geometry, outputs, firmware, evidence):
    """Accept only exact set partitions; never apply native transforms twice."""
    if evidence is not None:
        _layout_need(isinstance(evidence, WireEvidence) and evidence.firmware == firmware
                     and evidence.geometry_revision == revision(geometry), "not-supported")
        expansion = evidence.expansion
    else:
        _layout_need(firmware == "0.15.3" and geometry["matrix"] is None, "not-supported")
        expansion = []
        for seg in geometry["segments"]:
            length = seg["stop"]-seg["start"]
            _layout_need(seg["offset"] < length and seg["grouping"] <= 255 and seg["spacing"] <= 255,
                         "not-supported")
            n = math.ceil(length/(seg["grouping"]+seg["spacing"]))
            n = (n+1)//2 if seg["mirror"] else n
            for i in range(n):
                base = i*(seg["grouping"]+seg["spacing"])
                if seg["reverse"]:
                    base = (length-1)//2-base if seg["mirror"] else length-1-base
                addresses = set()
                for j in range(seg["grouping"]):
                    p = base-j if seg["reverse"] else base+j
                    if 0 <= p < length:
                        addresses.add(seg["start"]+(p+seg["offset"]) % length)
                        if seg["mirror"]:
                            addresses.add(seg["start"]+(length-1-p+seg["offset"]) % length)
                expansion.append((seg["id"], i, tuple(sorted(addresses))))
    plan = {point: [] for point in outputs}
    covered = {point: set() for point in outputs}
    seen = set()
    for sid, index, addresses in expansion:
        _layout_need(_integer(sid, 0, 255) and _integer(index, 0, 65534)
                     and (sid, index) not in seen and bool(addresses))
        seen.add((sid, index))
        _layout_need(all(_integer(a, 0, geometry["led_count"]-1) for a in addresses)
                     and len(addresses) == len(set(addresses)))
        selected = [pid for pid, destinations in outputs.items()
                    if pid.startswith(f"seg:{sid}:") and set(addresses) <= destinations]
        _layout_need(len(selected) == 1, "not-supported")
        pid = selected[0]
        _layout_need(not covered[pid].intersection(addresses), "not-supported")
        covered[pid].update(addresses)
        plan[pid].append(index)
    _layout_need(all(covered[pid] == destinations for pid, destinations in outputs.items()), "not-supported")
    return {pid: tuple(sorted(indices)) for pid, indices in plan.items()}


class WledAdapter:
    """Direct-only adapter. HA mode is owned by the separate HA adapter."""

    def __init__(self, config: AdapterConfig, *, transport: WledTransport,
                 segment_ids=(0,), evidence=None, is_current=None):
        _need(config.adapter == "wled" and config.mode == "direct", "unsupported")
        _need(isinstance(transport, WledTransport) and isinstance(segment_ids, tuple)
              and 1 <= len(segment_ids) <= 256
              and all(_integer(s, 0, 255) for s in segment_ids)
              and len(set(segment_ids)) == len(segment_ids))
        self.config, self.transport, self.clock = config, transport, transport.clock
        self.segment_ids, self.evidence = tuple(sorted(segment_ids)), deepcopy(evidence)
        self._current = is_current or (lambda: True)
        self._snapshot_lock = threading.RLock()
        self._generation = 0
        self._obs = RouteObservation(selected="direct", direct_paired=True, guard_known=False)
        self._layout = self._effects = self._frame = None
        self._layout_reason = "device-unreachable"
        self._effects_invalid = False
        self._info = self._state = None
        self._state_at = self._info_at = None
        self._state_observed = None
        self._layout_map_id = self._layout_firmware = None
        self._layout_map = None
        self._last_layout_attempt = self._last_list_attempt = None
        self._expected = None
        self._owned_freezes = set()
        self._plan = {}

    def observe(self):
        return self._obs

    def truth(self, *, at=None):
        return connection_truth(self.config, self._obs, at or self.clock())

    def capabilities(self, *, at=None):
        now = at or self.clock()
        supported = self._obs.supported
        return capabilities(self.config, self.truth(at=now), Support(supported, supported, supported, supported),
                            self.read_layout(at=now).status == "ready",
                            self._effects is not None and not self._effects_invalid and self._effects.list_valid(now))

    def read_layout(self, *, at=None):
        result = self._layout.read(at or self.clock()) if self._layout else Layout(
            "unsupported" if self._layout_reason == "not-supported" else "unavailable", reason=self._layout_reason)
        return deepcopy(result)

    def read_effects(self, *, at=None):
        if self._effects_invalid:
            return Effects("unavailable", reason="size-limit")
        return deepcopy(self._effects.read(at or self.clock()) if self._effects else
                        Effects("unavailable", reason="device-unreachable"))

    def read_frame(self):
        return dict(contract_version=3, light=self.config.light, frame=deepcopy(self._frame))

    def pairing_status(self):
        return True

    def pairing_start(self):
        _need(not self.config.listed_only, "listed-only")
        return PairingReply(200, True)

    def cancel(self):
        """Controller generation fence; no device write or implicit resume."""
        with self._snapshot_lock:
            self._generation += 1
            self._frame = None

    def _fence(self):
        generation = self._generation
        return lambda: generation == self._generation and self._current()

    def _get(self, path, deadline, fence):
        return self.transport.call("GET", path, deadline=deadline, is_current=fence)

    def _snapshot(self, deadline, fence, *, force=False):
        # Coalesce scheduler surfaces; a routine poll never starts <5s apart.
        now = self.clock()
        attempted = False
        if force or not fresh(self._info_at, now.mono, 4.999999):
            attempted = True
            info = self._get("/json/info", deadline, fence)
            _need(isinstance(info, dict) and isinstance(info.get("leds"), dict)
                  and _integer(info["leds"].get("count"), 1, 65535)
                  and type(info.get("live")) is bool, "device-unreachable")
            self._info, self._info_at = info, self.clock().mono
        if force or not fresh(self._state_at, self.clock().mono, 4.999999):
            attempted = True
            state = self._get("/json/state", deadline, fence)
            _need(isinstance(state, dict) and type(state.get("on")) is bool
                  and isinstance(state.get("seg"), list)
                  and _integer(state.get("pl"), -1, 65535), "device-unreachable")
            self._state_observed = self.clock()
            self._state, self._state_at = state, self._state_observed.mono
        info, state = self._info, self._state
        syncing = info["live"]
        # Unowned freezes and active playlists are other owners, never cleared.
        syncing |= state.get("pl", -1) != -1
        for seg in state["seg"]:
            _need(isinstance(seg, dict) and _integer(seg.get("id"), 0, 255)
                  and type(seg.get("frz")) is bool, "device-unreachable")
            syncing |= seg["frz"] and seg["id"] not in self._owned_freezes
        # A normal state write can notify other controllers when UDP sending
        # is enabled. Never change that configuration or indirectly drive an
        # unreviewed output. The private deployment must establish send=false.
        udpn = state.get("udpn")
        isolated = isinstance(udpn, dict) and udpn.get("send") is False
        if syncing:
            self.cancel()
            self._owned_freezes.clear()
            self._expected = None
        elif self._expected is not None:
            # Compare only commanded runtime fields, not private names or
            # vendor telemetry. A non-echo change ends ownership immediately.
            expected = self._expected
            by_id = {s["id"]: s for s in state["seg"]}
            changed = any(state.get(k) != v for k, v in expected.items() if k != "seg")
            changed |= any(any(by_id.get(s["id"], {}).get(k) != v for k, v in s.items())
                           for s in expected["seg"])
            if changed:
                self.cancel()
                self._owned_freezes.clear()
                self._expected = None
                syncing = any(s.get("frz") is True for s in state["seg"])
        self._obs = replace(self._obs, direct_health=max(self._info_at, self._state_at),
                            checked_at=now.wall if attempted else self._obs.checked_at,
                            external_sync=bool(syncing), guard_known=True, supported=isolated)
        return info, state

    def refresh(self, surface):
        _need(surface in ("health", "layout", "effect-list", "current"))
        if surface in ("layout", "effect-list"):
            attribute = "_last_layout_attempt" if surface == "layout" else "_last_list_attempt"
            if fresh(getattr(self, attribute), self.clock().mono, 4.999999):
                return
            setattr(self, attribute, self.clock().mono)
        fence, deadline = self._fence(), self.clock().mono+3
        try:
            with self.transport.operation():
                if surface == "effect-list":
                    raw = self._get("/json/eff", deadline, fence)
                    _need(isinstance(raw, list) and len(raw) <= 512, "size-limit")
                    items = tuple(sorted((EffectRef(f"wled:{i}", label) for i, label in enumerate(raw)), key=lambda r: r.id))
                    old = self._effects
                    cache = EffectsCache(items, old.current if old else (), self.clock(),
                                         old.observed if old else Moment(0, -31), unknown_current=old.unknown_current if old else True)
                    require_fits(cache.read(self.clock()).envelope(self.config.light))
                    _need(fence(), "stale")
                    self._effects, self._effects_invalid = cache, False
                    return
                info, state = self._snapshot(deadline, fence)
                if surface == "layout":
                    self._refresh_layout(info, state, deadline, fence)
                if surface in ("current", "health") and self._effects:
                    self._refresh_current(state)
        except _LayoutFailure as error:
            self._layout, self._plan, self._layout_reason = None, {}, error.reason
            self.cancel()
        except AdapterError as error:
            if error.word == "size-limit" and surface in ("effect-list", "current", "health"):
                self._effects, self._effects_invalid = None, True
            elif error.word == "size-limit" and surface == "layout":
                self._layout, self._plan, self._layout_reason = None, {}, "size-limit"
                self.cancel()
            elif error.word == "stale":
                return
            else:
                self._obs = replace(self._obs, direct_health=None, checked_at=self.clock().wall, guard_known=False)
                self._info_at = self._state_at = None
                self.cancel()
                if surface == "layout" and self._layout:
                    self._layout = replace(self._layout, failed=True)
                if surface in ("effect-list", "current", "health") and self._effects:
                    self._effects = replace(self._effects, failed=True)

    def _active_map(self, map_id, deadline, fence):
        try:
            raw = self._get(f"/ledmap{map_id if map_id else ''}.json", deadline, fence)
        except WledMissingMap:
            return None
        _layout_need(isinstance(raw, dict) and isinstance(raw.get("map"), list))
        return raw

    def _refresh_layout(self, info, state, deadline, fence):
        count, matrix = info["leds"]["count"], None
        dims = info["leds"].get("matrix")
        map_id = state.get("ledmap", 0)
        _layout_need(_integer(map_id, 0, 999))
        raw = self._active_map(map_id, deadline, fence)
        if dims is not None:
            _layout_need(isinstance(dims, dict) and _integer(dims.get("w"), 1, 4096)
                         and _integer(dims.get("h"), 1, 4096))
            width, height = dims["w"], dims["h"]
            _layout_need(width*height <= 4096, "size-limit")
            # Dimensions cannot establish wiring. A missing file requires a
            # separately reviewed device-matrix fixture, never a guessed grid.
            source = "ledmap"
            if raw is None:
                _layout_need(map_id == 0 and isinstance(self.evidence, WireEvidence)
                             and self.evidence.device_matrix is not None, "not-supported")
                raw_matrix = dict(map=list(self.evidence.device_matrix))
                source = "device-matrix"
            else:
                raw_matrix = raw
            _layout_need(isinstance(raw_matrix, dict) and isinstance(raw_matrix.get("map"), list)
                         and len(raw_matrix["map"]) == width*height
                         and raw_matrix.get("width", width) == width and raw_matrix.get("height", height) == height)
            mapping = raw_matrix["map"]
            _layout_need(all(_integer(a, -1, count-1) for a in mapping))
            occupied = [a for a in mapping if a != -1]
            _layout_need(len(occupied) == len(set(occupied)))
            _layout_need(len(occupied) <= MAX_LAYOUT_POINTS, "size-limit")
            matrix = dict(width=width, height=height, map=mapping, source=source)
            # Pin map identity across reads, including an explicit map change.
            latest = self._get("/json/state", deadline, fence)
            _layout_need(latest.get("ledmap", 0) == map_id and latest.get("seg") == state.get("seg"))
        else:
            _layout_need(map_id == 0, "not-supported")
            # A 1D ledmap.json may remap the strip even with ledmap=0. Until a
            # reviewed 1D-map contract exists, only a confirmed missing map or
            # the explicit identity map is eligible; never assume identity.
            _layout_need(raw is None or raw["map"] == list(range(count)), "not-supported")
        segments = _segments(state, self.segment_ids, count, matrix)
        geometry = dict(type="wled", led_count=count, matrix=matrix, segments=segments)
        path, outputs = _contract_samples(segments, matrix)
        plan = _wire_plan(geometry, outputs, info.get("ver"), self.evidence)
        candidate = LayoutCache(geometry, path, self.clock())
        require_fits(candidate.read(self.clock()).envelope(self.config.light))
        # Device buffer is another independent acceptance limit. Preflight a
        # complete worst-case hex frame before exposing spatial capability.
        dummy = {pid: "FFFFFF" for pid in plan}
        payload = self._pixel_body(dummy, plan)
        _layout_need(len(canonical_bytes(payload)) <= self.transport.max_write_bytes, "size-limit")
        _need(fence(), "stale")
        if self._layout and self._layout.read(self.clock()).revision != candidate.read(self.clock()).revision:
            self.cancel()
        self._layout, self._plan, self._layout_reason = candidate, plan, None
        self._layout_map_id, self._layout_firmware = map_id, info.get("ver")
        self._layout_map = deepcopy(raw)

    def _refresh_current(self, state):
        by_id = {seg.get("id"): seg for seg in state["seg"]}
        refs = {ref.id: ref for ref in self._effects.items}
        current, known = [], (set(by_id) == set(self.segment_ids) and len(state["seg"]) == len(self.segment_ids))
        for sid in self.segment_ids:
            seg = by_id.get(sid, {})
            fx = seg.get("fx")
            if not _integer(fx, 0, 65535):
                known = False
                continue
            ref = refs.get(f"wled:{fx}")
            if fx != 0 and ref is None:
                known = False
            current.append(EffectCurrent(f"segment:{sid}", None if fx == 0 or seg.get("frz") is True else ref))
        candidate = replace(self._effects, current=tuple(current) if known else (),
                            observed=self._state_observed, failed=False, unknown_current=not known)
        require_fits(candidate.read(self.clock()).envelope(self.config.light))
        self._effects = candidate

    def _allow(self):
        _need(not self.config.listed_only, "listed-only")
        truth = self.truth()
        _need(truth.state == "ready", truth.connection["blocked"] or "device-unreachable")

    def _publish(self, samples, settings, effect=None):
        sent = dict(at=round(self.clock().wall, 4), route="direct", **asdict(settings),
                    effect=asdict(effect) if effect else None, confirmation="response")
        if effect:
            sent["program"] = None
        public = [asdict(sample) for sample in samples]
        result = dict(sent=dict(sent, frame=revision(dict(sent=sent, samples=public))), samples=public)
        require_fits(dict(contract_version=3, light=self.config.light, frame=result))
        return result

    def _complete(self, samples, settings, fence, *, effect=None):
        # cancel() and publication share this lock. A completed transport reply
        # must not revive a frame canceled between handoff and publication.
        with self._snapshot_lock:
            _need(fence(), "stale")
            if effect is None:
                self._owned_freezes.update(self.segment_ids)
            else:
                self._owned_freezes.clear()
            self._frame = self._publish(samples, settings, effect)
            return deepcopy(self._frame)

    def _pixel_body(self, colours, plan=None):
        plan = self._plan if plan is None else plan
        segments = []
        for sid in self.segment_ids:
            pairs = sorted((index, colours[pid]) for pid, indices in plan.items()
                           if pid.startswith(f"seg:{sid}:") for index in indices)
            segments.append(dict(id=sid, on=True, bri=255, i=[v for pair in pairs for v in pair]))
        return dict(on=True, bri=255, tt=0, seg=segments)

    def _dispatch(self, body, fence, deadline, *, layout_revision=None, effect_id=None):
        validate_state(body, self.segment_ids, self._owned_freezes)
        _need(len(canonical_bytes(body)) <= self.transport.max_write_bytes, "size-limit")
        accepted = False
        def preflight():
            self._allow()
            if layout_revision is not None:
                layout = self.read_layout()
                _need(layout.status == "ready" and layout.revision == layout_revision, "cache-stale")
            if effect_id is not None:
                _need(self._effects is not None and not self._effects_invalid
                      and self._effects.list_valid(self.clock()), "cache-stale")
                _need(any(ref.id == effect_id for ref in self._effects.items))
        try:
            with self.transport.operation():
                info, state = self._snapshot(deadline, fence, force=True)
                self._allow()
                # Explicit outputs are immutable reviewed configuration. A new
                # active segment disables writes, including master power.
                raw = [s for s in state["seg"] if s.get("start") != s.get("stop")]
                _need(len(raw) == len(self.segment_ids) and {s["id"] for s in raw} == set(self.segment_ids), "unsupported")
                if layout_revision is not None:
                    layout = self.read_layout()
                    _need(layout.status == "ready" and layout.revision == layout_revision, "cache-stale")
                    try:
                        segments = _segments(state, self.segment_ids, info["leds"]["count"], layout.geometry["matrix"])
                    except _LayoutFailure:
                        raise AdapterError("cache-stale") from None
                    _need(segments == layout.geometry["segments"]
                          and info["leds"]["count"] == layout.geometry["led_count"], "cache-stale")
                    _need(state.get("ledmap", 0) == self._layout_map_id
                          and info.get("ver") == self._layout_firmware, "cache-stale")
                    matrix = layout.geometry["matrix"]
                    dims = dict(w=matrix["width"], h=matrix["height"]) if matrix else None
                    _need(info["leds"].get("matrix") == dims, "cache-stale")
                    try:
                        mapping = self._active_map(self._layout_map_id, deadline, fence)
                    except _LayoutFailure:
                        raise AdapterError("cache-stale") from None
                    _need(mapping == self._layout_map, "cache-stale")
                # WLED cannot reliably power up and set individual pixels in
                # one request. Prepare brightness/power first; every POST uses
                # the same deadline, guard and generation. No colour snapshot
                # is published until the final response.
                if any("i" in s for s in body["seg"]) and (not state["on"] or state.get("bri") != body["bri"]):
                    prep = dict(on=True, bri=body["bri"], tt=0,
                                seg=[dict(id=sid, on=True, bri=255) for sid in self.segment_ids])
                    self.transport.call("POST", "/json/state", prep, deadline=deadline, is_current=fence,
                                        segment_ids=self.segment_ids, owned_freezes=self._owned_freezes, before_send=preflight)
                    accepted = True
                self.transport.call("POST", "/json/state", body, deadline=deadline, is_current=fence,
                                    segment_ids=self.segment_ids, owned_freezes=self._owned_freezes, before_send=preflight)
                accepted = True
                _need(fence(), "stale")
                self._expected = {k: v for k, v in body.items() if k in ("on", "bri")}
                self._expected["seg"] = [dict({k: v for k, v in s.items() if k not in ("i",)},
                                              **({"frz": True} if "i" in s else {})) for s in body["seg"]]
                # Read caches must be revalidated after every command, not
                # rewritten as though an intended command were a readback.
                self._state_at = self._info_at = None
        except AdapterError as error:
            if accepted or error.word == "ambiguous-command":
                self.cancel()
                self._obs = replace(self._obs, ambiguous=True)
                self._owned_freezes.clear()
                raise AdapterError("ambiguous-command") from None
            if error.word in ("device-unreachable", "deadline-exceeded"):
                self._obs = replace(self._obs, direct_health=None, guard_known=False,
                                    checked_at=self.clock().wall)
                self._info_at = self._state_at = None
                self.cancel()
            raise

    def apply_colours(self, frame: ColourFrame):
        self._allow()
        _need(isinstance(frame, ColourFrame))
        _settings(frame.settings)
        _need(_number(frame.phase, 0, 1) and frame.phase < 1 and isinstance(frame.samples, tuple)
              and 1 <= len(frame.samples) <= MAX_FRAME_SAMPLES
              and all(hasattr(s, "point") and _colour(s.colour) for s in frame.samples))
        layout = self.read_layout()
        _need(layout.reason != "size-limit", "layout-size-limit")
        _need(layout.reason != "not-supported", "unsupported")
        _need(layout.status == "ready" and frame.layout_revision == layout.revision, "cache-stale")
        _need([s.point for s in frame.samples] == [p["id"] for p in layout.path["points"]])
        self._publish(frame.samples, frame.settings)  # full bound before I/O
        colours = {s.point: "".join(f"{v:02X}" for v in colour_rgb(s.colour)) for s in frame.samples}
        body = self._pixel_body(colours)
        body["bri"] = round(frame.settings.brightness*255/100)
        fence, deadline = self._fence(), self.clock().mono+3
        self._dispatch(body, fence, deadline, layout_revision=layout.revision)
        return self._complete(frame.samples, frame.settings, fence)

    def play_effect(self, effect, settings):
        self._allow()
        _settings(settings)
        _need(isinstance(effect, str))
        _need(not self._effects_invalid, "unsupported")
        _need(self._effects is not None and self._effects.list_valid(self.clock()), "cache-stale")
        ref = next((ref for ref in self._effects.items if ref.id == effect), None)
        _need(ref is not None)
        self._publish((), settings, ref)  # complete answer bound before I/O
        segments = [dict(id=sid, on=True, bri=255, fx=int(ref.id[5:]),
                         **({"frz": False} if sid in self._owned_freezes else {})) for sid in self.segment_ids]
        fence = self._fence()
        self._dispatch(dict(on=True, bri=round(settings.brightness*255/100), seg=segments),
                       fence, self.clock().mono+3, effect_id=effect)
        return self._complete((), settings, fence, effect=ref)

    def set_power(self, on, *, colour=None, brightness=200, transition=2):
        self._allow()
        _need(colour is None or isinstance(colour, Mapping))
        colour = dict(colour) if colour is not None else None
        _need(type(on) is bool and _integer(brightness, 1, 254) and _number(transition, 0, 3600)
              and (colour is None or _colour(colour)))
        segments = []
        for sid in self.segment_ids:
            seg = dict(id=sid, on=on, bri=255)
            if on and colour is not None:
                seg["col"] = [list(colour_rgb(colour))]
                seg["fx"] = 0
            if sid in self._owned_freezes:
                seg["frz"] = False
            segments.append(seg)
        self._dispatch(dict(on=on, bri=round(brightness*255/254), tt=round(transition*10), seg=segments),
                       self._fence(), self.clock().mono+3)
        self._owned_freezes.clear()
        self.cancel()
