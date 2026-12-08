"""Guarded WLED JSON adapter; importing/constructing it performs no I/O.

Inject a reviewed controller request callable, a monotonic clock and explicit
segment IDs. No discovery, credentials, config reads or persistent device writes.
Private recovery storage is explicitly prepared/injected before construction;
its cached startup snapshot is read without I/O and commits precede dispatch.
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
from functools import wraps
import colorsys
import json
import logging
import math
import re
import threading
import time

from .base import (
    Adapter, AdapterConfig, AdapterError, AdapterSnapshot, ColourFrame, DispatchContext,
    DispatchRecord, DispatchResult, EffectCurrent, EffectRef, Effects,
    EffectsCache, Layout, LayoutCache, MAX_FRAME_SAMPLES, MAX_LAYOUT_POINTS,
    MAX_RAW_BYTES, Moment, PairingReply, PlaySettings, PrivateStateError, QuarantineState,
    ReconciliationSnapshot, RouteObservation, Support,
    canonical_bytes, capabilities, connection_truth, fresh, public_times, require_fits, revision,
)


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def _number(value, low, high):
    return type(value) in (int, float) and math.isfinite(value) and low <= value <= high


def _need(condition, word="bad-request"):
    if not condition:
        raise AdapterError(word)


def _mutation(*, passive=False):
    """Sanitized v2 admission; dispatch accounting is returned by _dispatch itself."""
    def decorate(method):
        @wraps(method)
        def call(self, *args, context=None, **kwargs):
            if not passive and self.config.listed_only:
                return self._result("not-sent", error="listed-only")
            stopping = method.__name__ == "set_power" and kwargs.get("stop", False) is True
            if stopping:
                self.cancel()
            generation = self._generation
            try:
                self._check_context(context)
                return method(self, *args, context=context, **kwargs)
            except AdapterError as error:
                return self._result("not-sent", error="deadline-exceeded" if error.word == "stale" else error.word,
                                    cancelled=stopping or generation != self._generation)
            except Exception:
                return self._result("not-sent", error="internal", cancelled=stopping or generation != self._generation)
        return call
    return decorate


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


class WledNotSent(Exception):
    """Binding proof that no request bytes were transmitted (e.g. connect failure)."""


class WledPending(Exception):
    """Caller deadline expired; the reviewed binding still owns this request."""

    def __init__(self, attempt):
        super().__init__("pending")
        self.attempt = attempt


ROOT_STATE_KEYS = frozenset({"on", "bri", "tt", "seg"})
SEGMENT_STATE_KEYS = frozenset({"id", "on", "bri", "fx", "col", "frz", "i"})


@dataclass(frozen=True)
class DispatchStatus:
    """Private recovery journal record; controllers consume DispatchResult.

    Components are in dispatch order. Epoch identifies the physical outputs on
    this immutable direct binding. Cancellation never erases sent accounting.
    """
    outcome: str = "not-sent"
    components: tuple[str, ...] = ()
    cancelled: bool = False
    epoch: int | None = None
    segments: tuple[int, ...] = ()
    route: str = "direct"
    writes: tuple[int, ...] = ()
    binding: str = ""
    reclassified: tuple[tuple[int, str], ...] = ()


class WledCallError(AdapterError):
    def __init__(self, word, *, outcome="not-sent", write=None, skipped=False):
        super().__init__(word)
        self.outcome, self.write, self.skipped = outcome, write, skipped


def document_memory(value):
    """Conservative ArduinoJson 6 memory bound on 32-bit ESP targets.

    One 16-byte variant slot per object member/array element plus a root slot.
    Count every UTF-8 string and key, without deduplication. WLED 0.15.3 parses
    a mutable buffer (zero-copy strings), so counting strings is extra margin.
    This is document memory, independent of the encoded-body byte limit.
    """
    if isinstance(value, dict):
        return sum(16 + len(k.encode("utf-8")) + 1 + document_memory(v) for k, v in value.items())
    if isinstance(value, list):
        return sum(16 + document_memory(v) for v in value)
    return len(value.encode("utf-8")) + 1 if isinstance(value, str) else 0


def document_capacity(info, firmware="0.15.3"):
    # Reviewed 0.15.3 const.h: every ESP32 build except S2 uses 32767.
    # serializeInfo reports lowercase esp32/esp8266 or ESP.getChipModel().
    arch = info.get("arch")
    if info.get("ver") != firmware:
        return 0
    return {"esp32": 32767, "ESP32": 32767, "ESP32-S2": 24576,
            "ESP32-S3": 32767, "ESP32-C2": 32767, "ESP32-C3": 32767,
            "ESP32-C5": 32767, "ESP32-C6": 32767, "ESP32-C61": 32767,
            "ESP32-H2": 32767, "ESP32-P4": 32767,
            "esp8266": 10240, "ESP8266": 10240}.get(arch, 0) if isinstance(arch, str) else 0


def validate_state(body, segment_ids, owned_freezes=()):
    """Closed recursive write allowlist, called again at transport handoff.

    No arbitrary caller object can become a WLED command. Runtime brightness,
    one-shot transition, explicit segment power/colour/fx/freeze/individual data
    are the entire surface. In particular geometry/playlist/preset/live keys
    cannot be smuggled into a nested object or a colour array.
    """
    _need(isinstance(body, dict) and bool(body)
          and body.keys() <= ROOT_STATE_KEYS)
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
        _need(isinstance(seg, dict) and seg.keys() <= SEGMENT_STATE_KEYS)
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

    relaxation_seconds = 3

    def __init__(self, request, *, clock=None, wait=None, max_write_bytes=131072,
                 writes_settled=None, binding_id="configured", response_timeout=.25,
                 build_firmware="0.15.3"):
        _need(callable(request) and _integer(max_write_bytes, 256, 131072))
        _need(writes_settled is None or callable(writes_settled))
        _need(isinstance(binding_id, str) and re.fullmatch(r"[a-z0-9-]{1,64}", binding_id))
        _need(_number(response_timeout, .01, 2))
        _need(isinstance(build_firmware, str) and re.fullmatch(r"[a-zA-Z0-9.-]{1,48}", build_firmware))
        self.binding_id = binding_id
        self._request = request
        self.clock = clock or (lambda: Moment(time.time(), time.monotonic()))
        self._wait = wait or time.sleep
        self.max_write_bytes = min(max_write_bytes, 16383)
        self.response_timeout = response_timeout
        # An explicit reviewed build pin; alternate firmware must establish
        # compatibility with the same parser-capacity table independently.
        self.build_firmware = build_firmware
        # Must prove device-side completion, including requests whose socket
        # timed out. A released local permit or a newer GET is not that proof.
        self._writes_settled = writes_settled
        self._lock = threading.Lock()
        self._owner = None
        self._sequence = 0
        self._next_http = self._next_bulk = self._retry_at = 0
        self._failures = 0
        self._recovery_lock = threading.RLock()
        self._draining = None
        self._recoveries = {}

    @property
    def relaxation_profile(self):
        from .wled_io import WledHttpBinding
        return self._request.recovery_profile if isinstance(self._request, WledHttpBinding) else None

    @staticmethod
    def _write_outcome(result):
        if (isinstance(result, dict) and result.keys() == {"error"}
                and type(result["error"]) is int and result["error"] in (3, 9)):
            return "definitely-rejected"
        if isinstance(result, dict) and result == {"success": True} and type(result["success"]) is bool:
            return "accepted"
        return "uncertain"

    def _track_attempt(self, sequence, attempt, on_late=None):
        with self._recovery_lock:
            self._recoveries[sequence] = attempt
            self._draining = attempt
        def completed(done):
            try:
                outcome = self._write_outcome(_decode(done.result()))
            except Exception:
                outcome = "uncertain"
            with self._recovery_lock:
                if self._draining is done:
                    self._draining = None
            if on_late is not None:
                on_late(sequence, outcome)
        attempt.add_done_callback(completed)

    def restore_uncertain(self, writes):
        # The old process's sockets closed abortively on exit: zero linger
        # was installed before connecting. The coordinator-reviewed restart
        # barrier uses this process start as the verified close, followed by S.
        if self.relaxation_profile:
            with self._recovery_lock:
                for sequence in writes:
                    # A rebuild can reuse a transport whose old request still
                    # drains. Preserve its real close evidence and D + S.
                    if sequence not in self._recoveries:
                        self._recoveries[sequence] = self.clock().mono + self.relaxation_seconds

    def relaxation_ready(self, writes):
        if not self.relaxation_profile:
            return False
        with self._recovery_lock:
            now = self.clock().mono
            for sequence in writes:
                attempt = self._recoveries.get(sequence)
                if type(attempt) in (int, float):
                    if now < attempt:
                        return False
                # A known application reply may close gracefully. Retain the
                # same D + S barrier without calling its FIN abortive evidence.
                elif (attempt is None or not (attempt.closure_verified or getattr(attempt, "reply_validated", False))
                      or attempt.closed_at is None
                      or now < max(attempt.drain_until, attempt.closed_at) + self.relaxation_seconds):
                    return False
            return bool(writes)

    def settled(self, writes):
        return self._writes_settled is not None and self._writes_settled(tuple(writes)) is True

    def capacity(self, info):
        return document_capacity(info, self.build_firmware)

    @contextmanager
    def operation(self, *, deadline=None, is_current=lambda: True):
        # Separate permit spans bounded I/O; no cache/snapshot lock does.
        if self._owner == threading.get_ident():
            raise WledCallError("deadline-exceeded", skipped=True)
        while not self._lock.acquire(blocking=False):
            _need(is_current(), "stale")
            if deadline is None or self.clock().mono + self.response_timeout >= deadline:
                raise WledCallError("deadline-exceeded", skipped=True)
            if self._lock.acquire(timeout=min(.05, deadline-self.clock().mono-self.response_timeout)):
                break
        self._owner = threading.get_ident()
        try:
            _need(is_current(), "stale")
            with self._recovery_lock:
                draining = self._draining
            if draining is not None:
                if self.clock().mono >= draining.drain_until:
                    draining.abort()
                with self._recovery_lock:
                    if self._draining is not None:
                        raise WledCallError("deadline-exceeded", skipped=True)
            yield
        finally:
            self._owner = None
            self._lock.release()

    def call(self, method, path, body=None, *, deadline, is_current,
             segment_ids=(), owned_freezes=(), before_send=None, capacity=None,
             before_write=None, on_late=None):
        read = method == "GET" and body is None and (
            path in ("/json/info", "/json/state", "/json/si", "/json/eff")
            or re.fullmatch(r"/ledmap(?:[1-9][0-9]{0,2})?\.json", path))
        write = method == "POST" and path == "/json/state"
        _need(read or write, "unsupported")
        # Freeze the actual handoff copy, and validate it AFTER callbacks too.
        payload = deepcopy(body)
        def validate():
            if write:
                validate_state(payload, segment_ids, owned_freezes)
                _need(len(canonical_bytes(payload)) <= self.max_write_bytes, "size-limit")
                _need(capacity is not None and 16 + document_memory(payload) <= capacity, "size-limit")
        validate()
        _need(self._owner == threading.get_ident(), "deadline-exceeded")
        bulk = write and any("i" in s for s in payload["seg"])
        _need(is_current(), "stale")
        now = self.clock().mono
        if now < self._retry_at:
            raise WledCallError("deadline-exceeded", skipped=True)
        due = max(now, self._next_http, self._next_bulk if bulk else 0)
        if due + self.response_timeout > deadline:
            raise WledCallError("deadline-exceeded", skipped=True)
        if due > now:
            self._wait(due-now)
        if self.clock().mono + self.response_timeout > deadline:
            raise WledCallError("deadline-exceeded", skipped=True)
        _need(is_current(), "stale")
        if before_send is not None:
            before_send()
        validate()
        _need(is_current(), "stale")
        if self.clock().mono + self.response_timeout > deadline:
            raise WledCallError("deadline-exceeded", skipped=True)
        sequence = None
        if write:
            self._sequence += 1
            sequence = self._sequence
            if before_write is not None:
                before_write(sequence, payload)
                # Durable marking can wait on storage. Recheck current route,
                # ownership/freshness and the frozen payload at final handoff.
                if before_send is not None:
                    before_send()
                validate()
            _need(is_current(), "stale")
            if self.clock().mono + self.response_timeout > deadline:
                raise WledCallError("deadline-exceeded", skipped=True)
        # Storage/guards may have consumed time since slot reservation. Charge
        # spacing from actual handoff, so the next request cannot burst.
        now = self.clock().mono
        self._next_http = now + .5
        if bulk:
            self._next_bulk = now + 1
        try:
            value = self._request(method, path, payload, deadline=deadline, is_current=is_current)
            result = _decode(value)
        except WledPending as error:
            if write:
                self._track_attempt(sequence, error.attempt, on_late)
            else:
                # Reads have no potentially effective command to drain. Abort
                # at their caller deadline, retaining the lane only until the
                # close finishes. Never retain their result as an observation.
                error.attempt.abort()
            raise WledCallError("ambiguous-command" if write else "device-unreachable",
                                outcome="uncertain" if write else "not-sent", write=sequence) from None
        except WledNotSent:
            raise WledCallError("device-unreachable") from None
        except WledMissingMap:
            if read and path.startswith("/ledmap"):
                raise WledMissingMap() from None
            raise WledCallError("ambiguous-command" if write else "device-unreachable",
                                outcome="uncertain" if write else "not-sent", write=sequence) from None
        except WledThrottle as error:
            self._failures += 1
            delay = error.retry_after
            if not _number(delay, 0, 60):
                delay = (1, 2, 4, 8, 16, 30)[min(self._failures-1, 5)]
            self._retry_at = self.clock().mono + delay
            if write and self.relaxation_profile:
                self._track_attempt(sequence, self._request.last_attempt, on_late)
            # A generic HTTP/intermediary refusal is no application proof.
            raise WledCallError("ambiguous-command" if write else "device-unreachable",
                                outcome="uncertain" if write else "not-sent", write=sequence,
                                skipped=read) from None
        except Exception:
            attempt = getattr(self._request, "last_attempt", None) if self.relaxation_profile else None
            if write and attempt is not None:
                self._track_attempt(sequence, attempt, on_late)
            raise WledCallError("ambiguous-command" if write else "device-unreachable",
                                outcome="uncertain" if write else "not-sent", write=sequence) from None
        self._failures = 0
        if write:
            # v0.15.3 wled_server.cpp rejects before deserializeState for these
            # two application errors. HTTP status alone is never sufficient.
            outcome = self._write_outcome(result)
            if outcome == "definitely-rejected":
                raise WledCallError("device-unreachable", outcome="definitely-rejected", write=sequence)
            if outcome == "uncertain":
                if self.relaxation_profile:
                    self._track_attempt(sequence, self._request.last_attempt, on_late)
                raise WledCallError("ambiguous-command", outcome="uncertain", write=sequence)
            # Preserve acceptance even after cancellation/timeout. The adapter
            # records ownership, then fences publication separately.
            return sequence
        _need(is_current(), "stale")
        _need(self.clock().mono < deadline, "deadline-exceeded")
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
    # LED locations are points. Use the emitting cell-centre box for BOTH
    # coordinates and aspect, excluding map gaps and unbound cells.
    if matrix is not None:
        cells = [(x, y) for seg in segments
                 for y in range(seg["start_y"], seg["stop_y"])
                 for x in range(seg["start"], seg["stop"])
                 if matrix["map"][y*matrix["width"]+x] != -1]
        _layout_need(bool(cells))
        left, right = min(x for x, _ in cells), max(x for x, _ in cells)
        top, bottom = min(y for _, y in cells), max(y for _, y in cells)
        width, height = right-left, bottom-top
    aspect = 1 if matrix is None or not width or not height else round(width/height, 4)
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
                x = (cx-left)/width if width else .5
                y = (cy-top)/height if height else .5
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


# WLED v0.15.3 FX.h mode IDs registered in FX.cpp's 2D block. These
# require a 2D segment, including the audio 2D modes. Never filter by label
# (names can be duplicated/renamed). Alternate builds need their own profile.
_EFFECTS_2D_0153 = frozenset((
    114, *range(118, 128), 139, 146, 149, 150, 152, 153, 154, 160, 162,
    164, 165, 166, 167, 168, *range(172, 179), 180, 181, 182, 183, 186,
))


def _effect_supported(info, state, index):
    all_2d = (isinstance(info["leds"].get("matrix"), dict)
              and all(all(_integer(s.get(k), 0, 65535) for k in ("start", "stop", "startY", "stopY"))
                      and s["stopY"]-s["startY"] > 1 and s["stop"]-s["start"] > 1 for s in state["seg"]))
    return all_2d or (index not in _EFFECTS_2D_0153 if info.get("ver") == "0.15.3" else index == 0)


class WledAdapter(Adapter):
    """Direct-only adapter. HA mode is owned by the separate HA adapter."""

    def __init__(self, config: AdapterConfig, *, transport: WledTransport,
                 segment_ids=(0,), evidence=None, is_current=None, quarantine=None, journal=None):
        _need(config.adapter == "wled" and config.mode == "direct", "unsupported")
        _need(isinstance(transport, WledTransport) and isinstance(segment_ids, tuple)
              and 1 <= len(segment_ids) <= 256
              and all(_integer(s, 0, 255) for s in segment_ids)
              and len(set(segment_ids)) == len(segment_ids))
        self.config, self.transport, self.clock = config, transport, transport.clock
        self.segment_ids, self.evidence = tuple(sorted(segment_ids)), deepcopy(evidence)
        binding = dict(light=config.light, segments=self.segment_ids, controller=transport.binding_id)
        if transport.relaxation_profile:
            binding["http_peer"] = revision(dict(profile=transport.relaxation_profile,
                address=str(transport._request.address), port=transport._request.port))
        self._binding = revision(binding)
        self._current = is_current or (lambda: True)
        self._snapshot_lock = threading.RLock()
        self._generation = 0
        self._run_ended = False
        self._obs = RouteObservation(selected="direct", direct_paired=True, guard_known=False)
        self._layout = self._effects = self._frame = None
        self._layout_reason = "device-unreachable"
        self._effects_invalid = False
        self._info = self._state = None
        self._state_at = self._info_at = None
        self._state_observed = None
        self._contact_failed = True
        self._layout_map_id = self._layout_firmware = None
        self._layout_map = None
        self._last_layout_attempt = self._last_list_attempt = None
        self._expected = None
        self._owned_freezes = set()
        self._plan = {}
        self._epoch = 0
        self._quarantine = None
        self._reconciliation = None
        self._dispatch_records = []
        self._dispatch_status = DispatchStatus(segments=self.segment_ids, binding=self._binding)
        self._last_end = None
        self._last_accepted = None
        self._poll_required = False
        self._journal = journal
        self._journal_lock = threading.RLock()
        self._journal_pending = None
        self._journal_commands = []
        self._late_results = {}
        self._monitors = []
        self._backoff_k = 0
        self._last_suspicion_wall = self._last_suspicion_mono = None
        self._suspicion_epoch = self._suspicion_until = None
        self._incidents = []
        self._storage_failed = False
        self._last_clearance = None
        self._intent = None
        _need(not self.transport.relaxation_profile or journal is not None, "unsupported")
        if journal is not None:
            _need(quarantine is None and callable(journal.load) and callable(journal.save))
            saved = journal.load()
            if saved is not None:
                self._restore_recovery(saved)
                quarantine = self._journal_pending
        if quarantine is not None:
            # The controller restores this private journal before admitting
            # output after restart. Construction never reads private storage.
            suspicion_only = (isinstance(quarantine, DispatchStatus)
                              and quarantine.epoch == self._suspicion_epoch and not quarantine.writes)
            _need(isinstance(quarantine, DispatchStatus) and quarantine.outcome == "uncertain"
                  and quarantine.route == "direct" and quarantine.segments == self.segment_ids
                  and quarantine.binding == self._binding
                  and _integer(quarantine.epoch, 1, 2**63-1) and quarantine.cancelled
                  and (suspicion_only or "uncertain" in quarantine.components and bool(quarantine.writes))
                  and (0 if suspicion_only else 1) <= len(quarantine.components) == len(quarantine.writes) <= 2
                  and all(c in ("accepted", "definitely-rejected", "uncertain") for c in quarantine.components)
                  and len(set(quarantine.writes)) == len(quarantine.writes)
                  and all(_integer(i, 1, 2**63-1) for i in quarantine.writes))
            self._quarantine = self._dispatch_status = quarantine
            self._epoch = quarantine.epoch
            self.transport._sequence = max((self.transport._sequence, *quarantine.writes))
            self._obs = replace(self._obs, ambiguous=True)
            self._run_ended = True
            self._last_end = "foreign" if quarantine.epoch == self._suspicion_epoch else "unknown"
            self._journal_pending = quarantine
            self.transport.restore_uncertain(tuple(w for w, c in zip(quarantine.writes, quarantine.components)
                                                   if c == "uncertain"))
            self._dispatch_records = [DispatchRecord(w, quarantine.epoch, self._late_results.get(w, c),
                late_reply=w in self._late_results) for w, c in zip(quarantine.writes, quarantine.components)]

    @staticmethod
    def _valid_controls(value):
        if not isinstance(value, dict) or not value.keys() <= {"on", "bri", "seg"}:
            return False
        if "on" in value and type(value["on"]) is not bool:
            return False
        if "bri" in value and not _integer(value["bri"], 1, 255):
            return False
        segments = value.get("seg", [])
        if not isinstance(segments, list) or len(segments) > 256:
            return False
        seen = set()
        for seg in segments:
            if (not isinstance(seg, dict) or not seg.keys() <= {"id", "on", "bri", "fx", "frz", "col"}
                    or not _integer(seg.get("id"), 0, 255) or seg["id"] in seen):
                return False
            seen.add(seg["id"])
            if any(k in seg and type(seg[k]) is not bool for k in ("on", "frz")):
                return False
            if any(k in seg and not _integer(seg[k], 0, high) for k, high in (("bri", 255), ("fx", 65535))):
                return False
            if "col" in seg and (not isinstance(seg["col"], list) or not 1 <= len(seg["col"]) <= 3
                    or any(not isinstance(c, list) or not 3 <= len(c) <= 4
                           or any(not _integer(v, 0, 255) for v in c) for c in seg["col"])):
                return False
        return True

    def _restore_recovery(self, saved):
        try:
            # Upgrade the old private journal in memory. Its former permanent
            # lock becomes a normal first-suspicion window, never an opt-out.
            if isinstance(saved, dict) and saved.get("version") == 1:
                _need(saved.keys() == {"version", "binding", "epoch", "sequence", "pending",
                    "commands", "late", "monitor", "disabled", "last_clearance", "intent"}
                    and type(saved["disabled"]) is bool)
                saved = deepcopy(saved)
                suspected = saved.pop("disabled")
                saved.update(version=2, backoff=dict(k=int(suspected),
                    last_wall=self.clock().wall if suspected else None,
                    epoch=saved["epoch"] if suspected else None), incidents=[])
                for monitor in saved["monitor"]:
                    # The old format had no transition baseline. A restored
                    # match alone cannot establish a new transition.
                    monitor["baseline"] = [True] * len(monitor["commands"])
            _need(isinstance(saved, dict) and saved.keys() == {
                "version", "binding", "epoch", "sequence", "pending", "commands", "late", "monitor",
                "backoff", "incidents", "last_clearance", "intent"})
            _need(saved["version"] == 2 and saved["binding"] == self._binding
                  and _integer(saved["epoch"], 0, 2**63-1) and _integer(saved["sequence"], 0, 2**63-1))
            backoff = saved["backoff"]
            _need(isinstance(backoff, dict) and backoff.keys() == {"k", "last_wall", "epoch"}
                  and _integer(backoff["k"], 0, 2**63-1))
            _need((backoff["k"] == 0 and backoff["last_wall"] is None and backoff["epoch"] is None)
                  or backoff["k"] > 0 and _number(backoff["last_wall"], 0, 1e12)
                  and _integer(backoff["epoch"], 1, saved["epoch"]))
            pending = saved["pending"]
            if pending is not None:
                _need(isinstance(pending, dict) and pending.keys() == asdict(DispatchStatus()).keys())
                pending = DispatchStatus(**dict(pending, components=tuple(pending["components"]),
                    segments=tuple(pending["segments"]), writes=tuple(pending["writes"]),
                    reclassified=tuple(tuple(v) for v in pending["reclassified"])))
                _need(pending.epoch == saved["epoch"] and pending.binding == self._binding
                      and pending.route == "direct" and pending.segments == self.segment_ids
                      and type(pending.cancelled) is bool
                      and len(pending.writes) == len(pending.components) <= 2
                      and len(set(pending.writes)) == len(pending.writes)
                      and all(_integer(w, 1, saved["sequence"]) for w in pending.writes)
                      and (pending.outcome == "accepted" and bool(pending.writes)
                           and all(c == "accepted" for c in pending.components)
                           or pending.outcome == "uncertain"))
            _need(isinstance(saved["commands"], list) and len(saved["commands"]) <= 2)
            for command in saved["commands"]:
                self._validate_command_record(command)
            _need((pending is None and not saved["commands"])
                  or pending is not None and tuple(c["write"] for c in saved["commands"]) == pending.writes)
            _need(isinstance(saved["late"], dict) and len(saved["late"]) <= 2)
            for write, outcome in saved["late"].items():
                _need(write.isdecimal() and _integer(int(write), 1, saved["sequence"])
                      and outcome in ("accepted", "definitely-rejected", "uncertain"))
            _need(isinstance(saved["monitor"], list) and len(saved["monitor"]) <= 32)
            monitors = []
            for monitor in saved["monitor"]:
                _need(isinstance(monitor, dict) and monitor.keys() == {"epoch", "commands", "until_wall", "baseline"}
                      and _integer(monitor["epoch"], 1, saved["epoch"])
                      and _number(monitor["until_wall"], 0, 1e12)
                      and isinstance(monitor["commands"], list) and len(monitor["commands"]) <= 2
                      and isinstance(monitor["baseline"], list)
                      and len(monitor["baseline"]) == len(monitor["commands"])
                      and all(type(b) is bool for b in monitor["baseline"]))
                for command in monitor["commands"]:
                    self._validate_command_record(command)
                # Restart extends diagnostic coverage rather than trusting an
                # earlier process's monotonic clock or a changed wall clock.
                monitors.append(dict(deepcopy(monitor), until_mono=self.clock().mono + 600))
            _need(isinstance(saved["incidents"], list) and len(saved["incidents"]) <= 32)
            for incident in saved["incidents"]:
                _need(isinstance(incident, dict) and incident.keys() == {"code", "epoch", "k", "at"}
                      and incident["code"] == "suspected-late-write"
                      and _integer(incident["epoch"], 1, saved["epoch"])
                      and _integer(incident["k"], 1, 2**63-1) and _number(incident["at"], 0, 1e12))
            clearance = saved["last_clearance"]
            _need(clearance is None or isinstance(clearance, dict) and clearance.keys() == {"epoch", "method"}
                  and _integer(clearance["epoch"], 1, saved["epoch"])
                  and clearance["method"] in ("proof", "cleared by relaxation"))
            _need(saved["intent"] is None or self._valid_controls(saved["intent"]))
            self._epoch = saved["epoch"]
            self.transport._sequence = max(self.transport._sequence, saved["sequence"])
            self._journal_pending, self._journal_commands = pending, deepcopy(saved["commands"])
            self._late_results = {int(k): v for k, v in saved["late"].items()}
            self._monitors, self._incidents = monitors, deepcopy(saved["incidents"])
            self._backoff_k = backoff["k"]
            self._last_suspicion_wall, self._suspicion_epoch = backoff["last_wall"], backoff["epoch"]
            if self._backoff_k:
                # Do not reuse another process's monotonic clock or trust wall
                # clock jumps. Restart conservatively starts both ages afresh.
                self._last_suspicion_mono = self.clock().mono
                self._suspicion_until = self.clock().mono + self._backoff_window()
            if pending is not None and pending.outcome == "accepted":
                # Recorded acceptance is authoritative even if a writer had
                # not compacted the record before crashing. No monitor, replay
                # or pixel receipt is manufactured from this bookkeeping.
                self._journal_pending, self._journal_commands, self._late_results = None, [], {}
            self._last_clearance, self._intent = deepcopy(clearance), deepcopy(saved["intent"])
        except Exception:
            # Untrusted recovery state never becomes a clean startup.
            reject = getattr(self._journal, "reject", None)
            if callable(reject):
                reject()
                raise PrivateStateError() from None
            raise AdapterError("ambiguous-command") from None

    def _validate_command_record(self, command):
        _need(isinstance(command, dict) and command.keys() == {"write", "controls", "pixels"}
              and _integer(command["write"], 1, 2**63-1) and self._valid_controls(command["controls"])
              and type(command["pixels"]) is bool
              and all(s["id"] in self.segment_ids for s in command["controls"].get("seg", [])))

    def _save_recovery(self, deadline=None):
        if self._journal is None:
            return
        deadline = self.clock().mono + 3 if deadline is None else deadline
        # Serialize disk commits separately. Passive readers/cancellation never
        # wait for fsync while holding the controller snapshot lock.
        acquired = self._journal_lock.acquire(timeout=max(0, deadline-self.clock().mono))
        try:
            _need(acquired, "ambiguous-command")
            with self._snapshot_lock:
                saved = dict(version=2, binding=self._binding, epoch=self._epoch, sequence=self.transport._sequence,
                    pending=asdict(self._journal_pending) if self._journal_pending else None,
                    commands=deepcopy(self._journal_commands), late={str(k): v for k, v in self._late_results.items()},
                    monitor=[{k: deepcopy(v) for k, v in m.items() if k != "until_mono"} for m in self._monitors],
                    backoff=dict(k=self._backoff_k, last_wall=self._last_suspicion_wall, epoch=self._suspicion_epoch),
                    incidents=deepcopy(self._incidents), last_clearance=deepcopy(self._last_clearance),
                    intent=deepcopy(self._intent))
            self._journal.save(saved, deadline=deadline, mono=lambda: self.clock().mono)
            with self._snapshot_lock:
                self._storage_failed = False
        except Exception:
            with self._snapshot_lock:
                self._storage_failed = True
            # A disk miss does not establish a transmitted command. Callers
            # retain any existing quarantine; a pre-send miss is not-sent.
            raise AdapterError("deadline-exceeded") from None
        finally:
            if acquired:
                self._journal_lock.release()

    def recovery_status(self):
        """Bounded private diagnostic model, with no raw device data."""
        with self._snapshot_lock:
            return dict(epoch=self._epoch, clearance=deepcopy(self._last_clearance),
                        storage_failed=self._storage_failed, suspected_late_write=self._backoff_k > 0,
                        k=self._backoff_k, last_suspicion=self._last_suspicion_wall,
                        window=self._backoff_window())

    def _backoff_window(self):
        seconds = self.transport.relaxation_seconds
        return max(seconds, min(seconds * 2**min(self._backoff_k, 63), 600))

    @staticmethod
    def _command_controls(body):
        return {k: deepcopy(v) for k, v in body.items() if k in ("on", "bri")} | dict(seg=[
            {k: deepcopy(v) for k, v in seg.items() if k not in ("i",)} for seg in body["seg"]])

    @staticmethod
    def _matches(controls, state):
        by_id = {s["id"]: s for s in state["seg"]}
        def matches(seg, key, value):
            observed = by_id.get(seg["id"], {}).get(key)
            # WLED reports all three colour slots; we write only the first.
            return (isinstance(observed, list) and observed[:len(value)] == value
                    if key == "col" else observed == value)
        return (all(state.get(k) == v for k, v in controls.items() if k != "seg")
                and all(all(matches(s, k, v) for k, v in s.items())
                        for s in controls.get("seg", [])))

    def _detect_late_write(self, state):
        before = deepcopy(self._monitors)
        self._monitors = [m for m in self._monitors if self.clock().mono <= m["until_mono"]]
        reset = (self._last_suspicion_mono is not None
                 and self.clock().mono - self._last_suspicion_mono >= 86400)
        if reset:
            self._backoff_k = 0
            self._last_suspicion_wall = self._last_suspicion_mono = None
            self._suspicion_epoch = self._suspicion_until = None
        suspected = False
        for monitor in self._monitors:
            keep, baseline = [], []
            for command, matched_before in zip(monitor["commands"], monitor["baseline"]):
                controls = command["controls"]
                # i is unobservable. id-only signatures cannot diagnose pixel
                # replay, nor can a match also consistent with current intent.
                meaningful = bool(controls.keys() - {"seg"}) or any(set(s)-{"id"} for s in controls["seg"])
                matched = self._matches(controls, state)
                if (meaningful and matched and not matched_before and self._intent is not None
                        and not self._matches(controls, self._intent)):
                    # Consume every qualifying signature on this transition.
                    # A cleared command can raise at most one suspicion, even
                    # after a second recovery or another process restart.
                    suspected = True
                else:
                    keep.append(command)
                    baseline.append(matched)
            monitor["commands"], monitor["baseline"] = keep, baseline
        self._monitors = [m for m in self._monitors if m["commands"]]
        if suspected:
            self._epoch += 1
            self._backoff_k = min(self._backoff_k + 1, 2**63-1)
            now = self.clock()
            self._last_suspicion_wall, self._last_suspicion_mono = now.wall, now.mono
            self._suspicion_epoch, self._suspicion_until = self._epoch, now.mono + self._backoff_window()
            previous = self._quarantine
            self._end_run()
            self._expected = None
            self._owned_freezes.clear()
            self._intent = self._controls(state)  # triggering observation is the new baseline
            self._obs = replace(self._obs, ambiguous=True)
            self._last_end = "foreign"
            # A suspicion itself sends no write. Keep any actual outstanding
            # work, but never re-arm the consumed signature at its clearance.
            self._quarantine = self._journal_pending = (replace(previous, epoch=self._epoch) if previous
                else DispatchStatus("uncertain", (), True, self._epoch, self.segment_ids, binding=self._binding))
            if previous is None:
                self._journal_commands, self._late_results = [], {}
            self._dispatch_status = self._quarantine
            self._incidents = (self._incidents + [dict(code="suspected-late-write",
                epoch=self._epoch, k=self._backoff_k, at=now.wall)])[-32:]
            logging.getLogger(__name__).warning("wled-suspected-late-write light=%s k=%s epoch=%s",
                                               self.config.light, self._backoff_k, self._epoch)
        return suspected or reset or before != self._monitors

    def _late_reply(self, sequence, outcome):
        with self._snapshot_lock:
            self._late_results[sequence] = outcome
            self._dispatch_records = [replace(record, outcome=outcome, draining=False, late_reply=True)
                                      if record.ordinal == sequence else record for record in self._dispatch_records]
            pending = self._quarantine
            if pending is not None and sequence in pending.writes:
                components = tuple(self._late_results.get(w, c) if c == "uncertain" else c
                                   for w, c in zip(pending.writes, pending.components))
                overall = ("uncertain" if "uncertain" in components else "accepted" if all(c == "accepted" for c in components)
                           else "known-partial" if "accepted" in components else "definitely-rejected")
                self._dispatch_status = replace(pending, outcome=overall, components=components,
                    reclassified=tuple(sorted(self._late_results.items())))
        # The durable pre-send record already preserves uncertainty. Late
        # classification is retained at the next journal commit; a callback
        # never extends the original caller's deadline to wait for disk I/O.

    def observe(self):
        with self._snapshot_lock:
            return deepcopy(self._obs)

    def _result(self, outcome, **kwargs):
        with self._snapshot_lock:
            return DispatchResult(outcome, quarantine_epoch=self._quarantine.epoch if self._quarantine else None,
                                  **kwargs)

    def _check_context(self, context):
        _need(isinstance(context, DispatchContext) and callable(context.is_current)
              and _number(context.deadline, 0, 1e100), "deadline-exceeded")
        _need(context.is_current() is True and self.clock().mono < context.deadline, "deadline-exceeded")

    @property
    def verified_direct(self):
        return True

    def snapshot(self):
        with self._snapshot_lock:
            pending = self._quarantine
            quarantine = (QuarantineState(pending.epoch, pending.route,
                tuple(f"segment:{sid}" for sid in pending.segments), pending.writes, pending.binding)
                if pending else None)
            records = {record.ordinal: record for record in self._dispatch_records}
            if pending:
                for ordinal, outcome in zip(pending.writes, pending.components):
                    records.setdefault(ordinal, DispatchRecord(ordinal, pending.epoch,
                        self._late_results.get(ordinal, outcome), late_reply=ordinal in self._late_results))
            with self.transport._recovery_lock:
                records = tuple(replace(record, draining=self.transport._recoveries.get(record.ordinal)
                                        is self.transport._draining and self.transport._draining is not None)
                                for record in records.values())[-32:]
            return deepcopy(AdapterSnapshot(self._obs, self._generation, quarantine,
                                             self._reconciliation, records))

    def connection_refusal(self, *, mode, fallback):
        with self._snapshot_lock:
            if self.config.listed_only:
                return "listed-only"
            if mode not in ("direct", "home-assistant") or type(fallback) is not bool:
                return "bad-request"
            # This binding owns direct WLED only; HA requires its own adapter.
            if mode == "home-assistant" or fallback:
                return "ha-unbound"
            return None

    def configure_connection(self, *, mode, fallback):
        with self._snapshot_lock:
            refusal = self.connection_refusal(mode=mode, fallback=fallback)
            if refusal:
                return self._result("not-sent", error=refusal)
            self.config = replace(self.config, mode=mode, fallback=fallback)
            return self._result("accepted")

    def clear_frame(self):
        with self._snapshot_lock:
            if self.config.listed_only:
                return self._result("not-sent", error="listed-only")
            self._frame = None
            return self._result("accepted")

    def effect_list_valid(self, *, at):
        with self._snapshot_lock:
            return bool(self._effects and not self._effects_invalid and self._effects.list_valid(at))

    @_mutation()
    def publish_frame(self, frame, *, context=None):
        with self._snapshot_lock:
            generation, previous = self._generation, deepcopy(self._frame)
        candidate = deepcopy(frame)
        _need(previous is not None and isinstance(candidate, dict) and candidate.keys() == {"sent", "samples"})
        _need(isinstance(candidate.get("sent"), dict))
        program = candidate["sent"].get("program")
        _need(isinstance(program, str) and re.fullmatch(r"[a-z0-9-]{1,24}", program))
        expected = deepcopy(previous)
        expected["sent"]["program"] = program
        sent = {key: value for key, value in expected["sent"].items() if key != "frame"}
        expected["sent"]["frame"] = revision(dict(sent=sent, samples=expected["samples"]))
        _need(candidate == expected)
        require_fits(dict(contract_version=3, light=self.config.light, frame=candidate))
        self._check_context(context)
        with self._snapshot_lock:
            _need(generation == self._generation and self._frame == previous, "deadline-exceeded")
            self._check_context(context)
            self._frame = candidate
            return self._result("accepted", frame=deepcopy(candidate))

    def dispatch_status(self):
        """Private recovery diagnostic; not the controller result channel."""
        with self._snapshot_lock:
            return self._dispatch_status

    def quarantine_status(self):
        """Private journal state; persist/reinject across controller restart."""
        with self._snapshot_lock:
            return self._quarantine

    def last_end(self):
        with self._snapshot_lock:
            return self._last_end

    def truth(self, *, at=None):
        obs = self.observe()
        truth = connection_truth(self.config, obs, at or self.clock())
        if truth.connection["blocked"] == "sync-unknown" and self._contact_failed:
            # Before first contact, retain a restored command's ambiguity.
            # Keep the unknown guard and output refusal in both cases.
            truth = replace(truth, connection=dict(truth.connection,
                blocked="ambiguous-command" if obs.ambiguous else "device-unreachable"))
        return truth

    def capabilities(self, *, at=None):
        with self._snapshot_lock:
            now = at or self.clock()
            supported = self._obs.supported
            return capabilities(self.config, self.truth(at=now), Support(supported, supported, supported, supported),
                                self.read_layout(at=now).status == "ready",
                                self._effects is not None and not self._effects_invalid and self._effects.list_valid(now))

    def read_layout(self, *, at=None):
        with self._snapshot_lock:
            result = self._layout.read(at or self.clock()) if self._layout else Layout(
                "unsupported" if self._layout_reason == "not-supported" else "unavailable", reason=self._layout_reason)
            return deepcopy(result)

    def read_effects(self, *, at=None):
        with self._snapshot_lock:
            if self._effects_invalid:
                return Effects("unavailable", reason="size-limit")
            return deepcopy(self._effects.read(at or self.clock()) if self._effects else
                            Effects("unavailable", reason="device-unreachable"))

    def read_frame(self):
        with self._snapshot_lock:
            return dict(contract_version=3, light=self.config.light, frame=deepcopy(self._frame))

    def pairing_status(self):
        return True

    @_mutation()
    def pairing_start(self, *, context=None):
        return self._result("accepted", pairing=PairingReply(200, True))

    def cancel(self):
        """Controller fence, admitting a new run; no device write."""
        with self._snapshot_lock:
            if self.config.listed_only:
                return self._result("not-sent", error="listed-only")
            self._cancel_local()
            return self._result("accepted", cancelled=True)

    def _cancel_local(self):
        with self._snapshot_lock:
            self._generation += 1
            self._run_ended = False
            self._frame = None
            self._dispatch_status = replace(self._dispatch_status, cancelled=True)

    def _end_run(self):
        """Adapter end: queued frames remain fenced until controller cancel."""
        with self._snapshot_lock:
            self._cancel_local()
            self._run_ended = True

    def _begin(self, context, *, stop=False):
        _need(not self.config.listed_only, "listed-only")
        with self._snapshot_lock:
            self._dispatch_status = DispatchStatus(cancelled=stop, segments=self.segment_ids,
                epoch=self._quarantine.epoch if self._quarantine else None, binding=self._binding)
            if stop:
                self.cancel()
            return self._fence(context)

    def _fence(self, context):
        generation = self._generation
        def current():
            return (generation == self._generation and self._current() is True
                    and context.is_current() is True and self.clock().mono < context.deadline)
        current.generation = generation
        return current

    def _finish_dispatch(self, result, fence):
        with self._snapshot_lock:
            if result.error is None and not fence():
                if fence.generation == self._generation:
                    self._end_run()
                return replace(result, error="deadline-exceeded", cancelled=True, frame=None)
            return result

    def _get(self, path, deadline, fence):
        return self.transport.call("GET", path, deadline=deadline, is_current=fence)

    @staticmethod
    def _validate_snapshot(info, state):
        _need(isinstance(info, dict) and isinstance(info.get("leds"), dict)
              and _integer(info["leds"].get("count"), 1, 65535)
              and type(info.get("live")) is bool, "device-unreachable")
        _need(isinstance(state, dict) and type(state.get("on")) is bool
              and _integer(state.get("bri"), 1, 255)
              and isinstance(state.get("seg"), list) and 1 <= len(state["seg"]) <= 256
              and _integer(state.get("pl"), -1, 65535), "device-unreachable")
        seen = set()
        for seg in state["seg"]:
            _need(isinstance(seg, dict) and _integer(seg.get("id"), 0, 255)
                  and seg["id"] not in seen and type(seg.get("frz")) is bool
                  and type(seg.get("on")) is bool and _integer(seg.get("bri"), 0, 255)
                  and _integer(seg.get("fx"), 0, 65535)
                  and isinstance(seg.get("col"), list) and bool(seg["col"])
                  and all(isinstance(c, list) and 3 <= len(c) <= 4
                          and all(_integer(v, 0, 255) for v in c) for c in seg["col"]),
                  "device-unreachable")
            seen.add(seg["id"])

    def _read_snapshot(self, deadline, fence):
        try:
            both = self._get("/json/si", deadline, fence)
        except WledCallError as error:
            if not error.skipped:
                with self._snapshot_lock:
                    self._contact_failed = True
            raise
        with self._snapshot_lock:
            self._contact_failed = False
        _need(isinstance(both, dict), "device-unreachable")
        info, state = both.get("info"), both.get("state")
        self._validate_snapshot(info, state)
        return info, state

    def _commit_snapshot(self, info, state, observed):
        # Called only in bounded commit sections. A frozen static look does
        # not establish a realtime owner, even after restart/manual adjustment.
        syncing = info["live"] or state["pl"] != -1
        udpn = state.get("udpn")
        isolated = isinstance(udpn, dict) and udpn.get("send") is False
        active = [s for s in state["seg"] if s.get("start") != s.get("stop")]
        isolated &= len(active) == len(self.segment_ids) and {s["id"] for s in active} == set(self.segment_ids)
        layout_changed = False
        if self._layout:
            geometry = self._layout.geometry
            matrix = geometry["matrix"]
            dims = dict(w=matrix["width"], h=matrix["height"]) if matrix else None
            try:
                layout_changed = (_segments(state, self.segment_ids, info["leds"]["count"], matrix) != geometry["segments"]
                    or info["leds"]["count"] != geometry["led_count"] or info["leds"].get("matrix") != dims
                    or state.get("ledmap", 0) != self._layout_map_id or info.get("ver") != self._layout_firmware)
            except _LayoutFailure:
                layout_changed = True
            if layout_changed:
                self._layout, self._plan, self._layout_reason = None, {}, "invalid-layout"
        changed = False
        if self._expected is not None:
            by_id = {s["id"]: s for s in state["seg"]}
            changed = any(state.get(k) != v for k, v in self._expected.items() if k != "seg")
            changed |= any(any(by_id.get(s["id"], {}).get(k) != v for k, v in s.items())
                           for s in self._expected["seg"])
        unowned_freeze = any(s["frz"] and s["id"] not in self._owned_freezes for s in state["seg"])
        if syncing or changed or unowned_freeze or layout_changed or not isolated:
            if self._frame is not None or syncing:
                self._end_run()
            self._owned_freezes.clear()
            self._expected = None
            self._last_end = "foreign"
        persist = isolated and not syncing and not layout_changed and self._detect_late_write(state)
        self._info, self._state = info, state
        self._contact_failed = False
        if self._effects:
            items = tuple(ref for ref in self._effects.items if _effect_supported(info, state, int(ref.id[5:])))
            if items != self._effects.items:
                # Geometry can change between catalogue refreshes. Withdraw
                # newly incompatible modes without renewing list freshness.
                self._effects = replace(self._effects, items=items, current=(), unknown_current=True)
        self._info_at = self._state_at = observed.mono
        self._state_observed = observed
        self._poll_required = False
        self._obs = replace(self._obs, direct_health=observed.mono, checked_at=observed.wall,
                            external_sync=bool(syncing), guard_known=True,
                            supported=bool(isolated and self.transport.capacity(info)))
        return persist

    def _snapshot(self, deadline, fence, *, force=False):
        # One combined health/current observation every 10 s; frames share it.
        with self._snapshot_lock:
            if not force and not self._poll_required and fresh(self._state_at, self.clock().mono, 9.999999):
                return deepcopy(self._info), deepcopy(self._state)
        info, state = self._read_snapshot(deadline, fence)
        observed = self.clock()
        with self._snapshot_lock:
            _need(fence(), "stale")
            persist = self._commit_snapshot(info, state, observed)
        if persist:
            self._save_recovery(deadline)
        return info, state

    def _read_failed(self, surface):
        with self._snapshot_lock:
            # A catalogue/map read failure does not invalidate route health.
            if surface in ("health", "current"):
                self._obs = replace(self._obs, direct_health=None, checked_at=self.clock().wall, guard_known=False)
                self._poll_required = True
                self._end_run()
            if surface == "layout" and self._layout:
                self._layout = replace(self._layout, failed=True)
            if surface in ("effect-list", "current") and self._effects:
                self._effects = replace(self._effects, failed=True)

    @_mutation(passive=True)
    def refresh(self, surface, *, force=False, context=None):
        _need(surface in ("health", "layout", "effect-list", "current"))
        deadline = context.deadline
        with self._snapshot_lock:
            health_due = force or self._poll_required or not fresh(self._state_at, self.clock().mono, 9.999999)
        with self._snapshot_lock:
            if surface in ("layout", "effect-list"):
                attribute = "_last_layout_attempt" if surface == "layout" else "_last_list_attempt"
                if not force and fresh(getattr(self, attribute), self.clock().mono, 4.999999):
                    return self._result("not-sent", error="deadline-exceeded")
        fence = self._fence(context)
        observing_health = False
        try:
            with self.transport.operation(deadline=deadline, is_current=fence):
                if surface == "effect-list":
                    info, state = self._snapshot(deadline, fence)
                    raw = self._get("/json/eff", deadline, fence)
                    _need(isinstance(raw, list) and len(raw) <= 512, "size-limit")
                    items = tuple(sorted((EffectRef(f"wled:{i}", label) for i, label in enumerate(raw)
                                          if label != "RSVD" and _effect_supported(info, state, i)), key=lambda r: r.id))
                    with self._snapshot_lock:
                        old = self._effects
                        cache = EffectsCache(items, old.current if old else (), self.clock(),
                                             old.observed if old else Moment(0, -31),
                                             unknown_current=old.unknown_current if old else True)
                        require_fits(cache.read(self.clock()).envelope(self.config.light))
                        _need(fence(), "stale")
                        self._effects, self._effects_invalid = cache, False
                        self._last_list_attempt = self.clock().mono
                    return self._result("accepted")
                observing_health = True
                info, state = self._snapshot(deadline, fence, force=force)
                observing_health = False
                if surface == "layout":
                    self._refresh_layout(info, state, deadline, fence)
                    with self._snapshot_lock:
                        self._last_layout_attempt = self.clock().mono
                if surface in ("current", "health"):
                    with self._snapshot_lock:
                        if self._effects:
                            self._refresh_current(state)
        except _LayoutFailure as error:
            with self._snapshot_lock:
                self._layout, self._plan, self._layout_reason = None, {}, error.reason
                self._end_run()
            return self._result("not-sent", error="unsupported")
        except AdapterError as error:
            if isinstance(error, WledCallError) and error.skipped or error.word == "stale":
                if surface in ("health", "current") and health_due:
                    with self._snapshot_lock:
                        self._poll_required = True
                return self._result("not-sent", error="deadline-exceeded" if error.word == "stale" else error.word)
            with self._snapshot_lock:
                if error.word == "size-limit" and surface in ("effect-list", "current", "health"):
                    self._effects, self._effects_invalid = None, True
                elif error.word == "size-limit" and surface == "layout":
                    self._layout, self._plan, self._layout_reason = None, {}, "size-limit"
                    self._end_run()
                else:
                    self._read_failed("health" if observing_health else surface)
                    if observing_health and surface == "layout" and self._layout:
                        self._layout = replace(self._layout, failed=True)
            return self._result("not-sent", error=error.word)
        return self._result("accepted")

    @_mutation(passive=True)
    def reconcile(self, *, epoch, context=None):
        """Scheduled while offline/stopped, independently of playback generation.

        Proof-based recovery and A7's named availability relaxation are distinct.
        /json/si then a validated map/segment identity covers the WLED evidence
        row. Pixel values are unobservable; clearing never creates a receipt.
        """
        deadline = context.deadline
        _need(_integer(epoch, 1, 2**63-1))
        with self._snapshot_lock:
            pending = self._quarantine
            _need(pending is not None and epoch == pending.epoch, "ambiguous-command")
        def current():
            with self._snapshot_lock:
                return (self._quarantine is not None and self._quarantine.epoch == pending.epoch
                        and context.is_current() is True and self.clock().mono < deadline)
        try:
            with self.transport.operation(deadline=deadline, is_current=current):
                # Retry failed storage before recovery. In particular a late
                # pre-send save must finish before a retirement supersedes it.
                if self._storage_failed:
                    self._save_recovery(deadline)
                suspicion = pending.epoch == self._suspicion_epoch
                uncertain_writes = tuple(w for w, c in zip(pending.writes, pending.components) if c == "uncertain")
                window_ready = not suspicion or self.clock().mono >= self._suspicion_until
                proof = bool(pending.writes) and self.transport.settled(pending.writes)
                relaxation = (not self._storage_failed and self._journal is not None
                              and self.transport.relaxation_profile
                              and (not uncertain_writes or self.transport.relaxation_ready(uncertain_writes)))
                if self._storage_failed or not window_ready or not (proof or relaxation):
                    # Health remains scheduled during an A9 window. These
                    # diagnostic observations can supersede an epoch, but can
                    # never serve as its post-window clearance evidence.
                    if suspicion and not fresh(self._state_at, self.clock().mono, 9.999999):
                        self._snapshot(deadline, current, force=True)
                    return self._result("not-sent", error="ambiguous-command")
                info, state = self._read_snapshot(deadline, current)
                raw = self._active_map(state.get("ledmap", 0), deadline, current)
                geometry = self._geometry(info, state, raw)
                # State/map identity must remain consistent across the map read.
                latest_info, latest_state = self._read_snapshot(deadline, current)
                _layout_need(self._geometry(latest_info, latest_state, raw) == geometry
                             and latest_state.get("ledmap", 0) == state.get("ledmap", 0)
                             and latest_info.get("ver") == info.get("ver"))
                observed = self.clock()
                if proof and not self.transport.settled(pending.writes):
                    return self._result("not-sent", error="ambiguous-command")
                if relaxation and (latest_info.get("ver") != "0.15.3"
                        or uncertain_writes and not self.transport.relaxation_ready(uncertain_writes)):
                    return self._result("not-sent", error="ambiguous-command")
                with self._snapshot_lock:
                    if not current():
                        return self._result("not-sent", error="deadline-exceeded")
                    if self._storage_failed:
                        return self._result("not-sent", error="deadline-exceeded")
                    # Preserve current external-sync and explicit membership
                    # guards. Clearance never makes an unsafe route writable.
                    if (latest_info["live"] or latest_state["pl"] != -1
                            or latest_state.get("udpn", {}).get("send") is not False
                            or not self.transport.capacity(latest_info)):
                        self._commit_snapshot(latest_info, latest_state, observed)
                        return self._result("not-sent", error="syncing" if latest_info["live"] or latest_state["pl"] != -1
                                            else "unsupported")
                    self._owned_freezes.clear()
                    self._expected = None
                    self._commit_snapshot(latest_info, latest_state, observed)
                    superseded = not current()
                    if not superseded:
                        self._intent = self._controls(latest_state)
                        if relaxation and not proof:
                            outcomes = dict(zip(pending.writes, pending.components)) | self._late_results
                            commands = [deepcopy(c) for c in self._journal_commands
                                        if outcomes.get(c["write"]) == "uncertain"]
                            if commands:
                                self._monitors = [m for m in self._monitors if observed.mono <= m["until_mono"]][-31:]
                                self._monitors.append(dict(epoch=pending.epoch, commands=commands,
                                    baseline=[self._matches(c["controls"], latest_state) for c in commands],
                                    until_wall=observed.wall + 600, until_mono=observed.mono + 600))
                        self._last_clearance = dict(epoch=pending.epoch,
                            method="proof" if proof else "cleared by relaxation")
                        self._journal_pending = None
                        self._journal_commands = []
                        self._late_results = {}
                # Durable retirement precedes the public atomic clearance.
                # If this observation found another transition, persist that
                # new quarantine instead; never retire it with an older epoch.
                self._save_recovery(deadline)
                with self._snapshot_lock:
                    if superseded or not current() or self._storage_failed:
                        return self._result("not-sent", error="deadline-exceeded")
                    self._reconciliation = ReconciliationSnapshot(pending.epoch, observed,
                        max(pending.writes, default=self.transport._sequence),
                        dict(**self._controls(latest_state), live=latest_info["live"],
                             playlist=latest_state["pl"], udp_send=latest_state["udpn"]["send"],
                             geometry=deepcopy(geometry), ledmap=latest_state.get("ledmap", 0),
                             firmware=latest_info["ver"]),
                        ordered=bool(proof), control_complete=True, ownership_complete=True,
                        device_derived=True, cleared_by_relaxation=bool(relaxation and not proof))
                    if relaxation and not proof:
                        self._dispatch_records = [replace(record, cleared_by_relaxation=True)
                            if record.ordinal in pending.writes else record for record in self._dispatch_records]
                    self._obs = replace(self._obs, ambiguous=False)
                    self._quarantine = None
                    self._frame = None
                    self._run_ended = True
                    if not suspicion:
                        self._last_end = "unknown"
                    with self.transport._recovery_lock:
                        for write in pending.writes:
                            self.transport._recoveries.pop(write, None)
                    if self._effects:
                        self._refresh_current(latest_state)
                return self._result("accepted")
        except AdapterError as error:
            if current() and error.word == "device-unreachable" and not getattr(error, "skipped", False):
                self._read_failed("health")
            return self._result("not-sent", error="deadline-exceeded" if error.word == "stale" else error.word)
        except _LayoutFailure:
            return self._result("not-sent", error="unsupported")

    def _active_map(self, map_id, deadline, fence):
        try:
            raw = self._get(f"/ledmap{map_id if map_id else ''}.json", deadline, fence)
        except WledMissingMap:
            return None
        _layout_need(isinstance(raw, dict) and isinstance(raw.get("map"), list))
        return raw

    def _geometry(self, info, state, raw):
        count, matrix = info["leds"]["count"], None
        dims = info["leds"].get("matrix")
        map_id = state.get("ledmap", 0)
        _layout_need(_integer(map_id, 0, 999))
        if raw is not None:
            _layout_need(len(raw["map"]) <= 4096, "size-limit")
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
        else:
            _layout_need(map_id == 0, "not-supported")
            # A 1D ledmap.json may remap the strip even with ledmap=0. Until a
            # reviewed 1D-map contract exists, only a confirmed missing map or
            # the explicit identity map is eligible; never assume identity.
            _layout_need(raw is None or raw["map"] == list(range(count)), "not-supported")
        segments = _segments(state, self.segment_ids, count, matrix)
        return dict(type="wled", led_count=count, matrix=matrix, segments=segments)

    def _refresh_layout(self, info, state, deadline, fence):
        _layout_need(self.transport.capacity(info) > 0, "not-supported")
        map_id = state.get("ledmap", 0)
        _layout_need(_integer(map_id, 0, 999))
        raw = self._active_map(map_id, deadline, fence)
        geometry = self._geometry(info, state, raw)
        # Do not publish geometry based on mismatched observations. Validate
        # the second response before accessing it (malformed JSON stays safe).
        latest_info, latest_state = self._read_snapshot(deadline, fence)
        _layout_need(self._geometry(latest_info, latest_state, raw) == geometry
                     and latest_state.get("ledmap", 0) == map_id
                     and latest_info.get("ver") == info.get("ver"))
        path, outputs = _contract_samples(geometry["segments"], geometry["matrix"])
        plan = _wire_plan(geometry, outputs, info.get("ver"), self.evidence)
        candidate = LayoutCache(geometry, path, self.clock())
        require_fits(candidate.read(self.clock()).envelope(self.config.light))
        # Device buffer is another independent acceptance limit. Preflight a
        # complete worst-case hex frame before exposing spatial capability.
        dummy = {pid: "FFFFFF" for pid in plan}
        payload = self._pixel_body(dummy, plan)
        _layout_need(len(canonical_bytes(payload)) <= self.transport.max_write_bytes
                     and 16 + document_memory(payload) <= self.transport.capacity(info), "size-limit")
        with self._snapshot_lock:
            _need(fence(), "stale")
            if self._layout and self._layout.read(self.clock()).revision != candidate.read(self.clock()).revision:
                self._end_run()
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
        sent = dict(at=self.clock().wall, route="direct", **asdict(settings),
                    effect=asdict(effect) if effect else None, confirmation="response")
        if effect:
            sent["program"] = None
        public = [asdict(sample) for sample in samples]
        result = public_times(dict(sent=sent, samples=public))
        result["sent"]["frame"] = revision(result)
        require_fits(dict(contract_version=3, light=self.config.light, frame=result))
        return result

    def _complete(self, samples, settings, fence, *, effect=None, write=None, deadline=None):
        # cancel() and publication share this lock. A completed transport reply
        # must not revive a frame canceled between handoff and publication.
        with self._snapshot_lock:
            if not fence() or write != self._last_accepted:
                raise AdapterError("stale")
            if deadline is None or self.clock().mono >= deadline:
                self._end_run()
                raise AdapterError("deadline-exceeded")
            frame = self._publish(samples, settings, effect)
            answer = deepcopy(frame)
            if self.clock().mono >= deadline:
                self._end_run()
                raise AdapterError("deadline-exceeded")
            _need(fence(), "stale")
            self._frame = frame
            return answer

    def _pixel_body(self, colours, plan=None, *, initial=True):
        plan = self._plan if plan is None else plan
        segments = []
        for sid in self.segment_ids:
            pairs = sorted((index, colours[pid]) for pid, indices in plan.items()
                           if pid.startswith(f"seg:{sid}:") for index in indices)
            segments.append(dict(id=sid, i=[v for pair in pairs for v in pair],
                                 **(dict(on=True, bri=255) if initial else {})))
        return dict(seg=segments, **(dict(on=True, bri=255, tt=0) if initial else {}))

    def _record_accepted(self, body, sequence):
        # Acceptance and freeze ownership survive a stale playback fence.
        # /json/state returns only success, no realtime-owner or pixel state.
        # Keep independently observed fields that this write preserves (fx in
        # particular); an i write itself overwrites frz and cannot witness it.
        expected = deepcopy(self._expected) if self._expected else self._controls(self._state)
        expected.update({k: v for k, v in body.items() if k in ("on", "bri")})
        by_id = {s["id"]: s for s in expected["seg"]}
        for s in body["seg"]:
            previous_colours = by_id[s["id"]].get("col", [])
            by_id[s["id"]].update({k: v for k, v in s.items() if k != "i"})
            if "col" in s:
                by_id[s["id"]]["col"] = deepcopy(s["col"] + previous_colours[len(s["col"]):])
            if "i" in s:
                by_id[s["id"]]["frz"] = True
        self._expected = expected
        self._intent = deepcopy(expected)
        for seg in body["seg"]:
            if "i" in seg:
                self._owned_freezes.add(seg["id"])
            elif seg.get("frz") is False:
                self._owned_freezes.discard(seg["id"])
        self._last_accepted = sequence

    def _controls(self, state):
        return dict(on=state["on"], bri=state["bri"], seg=[
            {k: deepcopy(s[k]) for k in ("id", "on", "bri", "fx", "frz", "col")}
            for s in state["seg"] if s["id"] in self.segment_ids])

    def _dispatch(self, body, fence, deadline, *, layout_revision=None, effect_id=None, complete=None):
        components, writes = [], []
        generation = fence.generation
        reading = False
        required_components = 1
        marked = False
        def result(outcome, *, error=None, cancelled=False, frame=None):
            with self._snapshot_lock:
                # The journal retains transmitted components only. Public batch
                # accounting additionally includes a remainder fenced pre-send.
                public_components = tuple(components + ["not-sent"] * (required_components-len(components)))
                known = {record.ordinal: record for record in self._dispatch_records}
                for ordinal, classification in zip(writes, components):
                    late = self._late_results.get(ordinal)
                    known[ordinal] = DispatchRecord(ordinal, self._epoch, late or classification,
                        late_reply=late is not None and classification == "uncertain")
                self._dispatch_records = list(known.values())[-32:]
                return self._result(outcome, components=public_components, error=error,
                                    cancelled=cancelled, frame=frame)
        def mark(sequence, payload):
            nonlocal marked
            with self._snapshot_lock:
                _need(fence(), "stale")
                if not marked:
                    self._epoch += 1
                    self._journal_commands = []
                    self._late_results = {}
                    marked = True
                self._journal_pending = DispatchStatus("uncertain", tuple(components + ["uncertain"]), True,
                    self._epoch, self.segment_ids, writes=tuple(writes + [sequence]), binding=self._binding)
                self._journal_commands.append(dict(write=sequence, controls=self._command_controls(payload),
                    pixels=any("i" in s for s in payload["seg"])))
            self._save_recovery(deadline)
        def preflight():
            with self._snapshot_lock:
                self._allow()
                _need(fence(), "stale")
                if layout_revision is not None:
                    layout = self.read_layout()
                    _need(layout.status == "ready" and layout.revision == layout_revision, "cache-stale")
                if effect_id is not None:
                    _need(self._effects is not None and not self._effects_invalid
                          and self._effects.list_valid(self.clock()), "cache-stale")
                    _need(any(ref.id == effect_id for ref in self._effects.items))
                # Static unknown freezes are foreign looks, not sync owners.
                # Off and fresh pixel output need no release. Colour/effects
                # need a verified owned freeze or refuse the unsupported look.
                by_id = {s["id"]: s for s in self._state["seg"]}
                for seg in body["seg"]:
                    _need(seg["id"] in by_id, "unsupported")
                    if ("col" in seg or "fx" in seg) and by_id[seg["id"]]["frz"]:
                        _need(seg["id"] in self._owned_freezes, "unsupported")

        def send(payload, capacity):
            try:
                sequence = self.transport.call("POST", "/json/state", payload, deadline=deadline,
                    is_current=fence, segment_ids=self.segment_ids, owned_freezes=tuple(self._owned_freezes),
                    before_send=preflight, capacity=capacity, before_write=mark, on_late=self._late_reply)
            except WledCallError as error:
                components.append(error.outcome)
                if error.write is not None:
                    writes.append(error.write)
                raise
            components.append("accepted")
            writes.append(sequence)
            with self._snapshot_lock:
                self._record_accepted(payload, sequence)
                self._late_results[sequence] = "accepted"
            # Definite responses remain definite. Only publication is fenced.
            _need(fence(), "stale")
            _need(self.clock().mono < deadline, "deadline-exceeded")
            return sequence

        try:
            with self.transport.operation(deadline=deadline if layout_revision is None else None, is_current=fence):
                reading = True
                # A root bri write implicitly turns an off 0.15.3 device on.
                # Explicit in-run brightness changes therefore require a new
                # power observation, rather than a cached on assumption.
                info, state = self._snapshot(deadline, fence,
                    force=layout_revision is None or "bri" in body and "on" not in body)
                reading = False
                preflight()
                body = deepcopy(body)
                for seg in body["seg"]:
                    if seg.get("frz") is False and seg["id"] not in self._owned_freezes:
                        seg.pop("frz")
                raw = [s for s in state["seg"] if s.get("start") != s.get("stop")]
                _need(len(raw) == len(self.segment_ids) and {s["id"] for s in raw} == set(self.segment_ids), "unsupported")
                if layout_revision is not None:
                    layout = self.read_layout()
                    try:
                        segments = _segments(state, self.segment_ids, info["leds"]["count"], layout.geometry["matrix"])
                    except _LayoutFailure:
                        raise AdapterError("cache-stale") from None
                    _need(segments == layout.geometry["segments"]
                          and info["leds"]["count"] == layout.geometry["led_count"]
                          and state.get("ledmap", 0) == self._layout_map_id
                          and info.get("ver") == self._layout_firmware, "cache-stale")
                    matrix = layout.geometry["matrix"]
                    dims = dict(w=matrix["width"], h=matrix["height"]) if matrix else None
                    _need(info["leds"].get("matrix") == dims, "cache-stale")
                capacity = self.transport.capacity(info)
                _need(capacity > 0, "unsupported")
                validate_state(body, self.segment_ids, self._owned_freezes)
                _need(16 + document_memory(body) <= capacity
                      and len(canonical_bytes(body)) <= self.transport.max_write_bytes, "size-limit")
                # Brightness is applied before i by 0.15.3. Only power-up
                # needs a separate preparation request. Do not falsify cache
                # observation times when using acknowledged commanded power.
                with self._snapshot_lock:
                    powered = self._expected.get("on", state["on"]) if self._expected else state["on"]
                if any("i" in s for s in body["seg"]) and not powered:
                    required_components = 2
                    prep = dict(on=True, bri=body["bri"], tt=0,
                                seg=[dict(id=sid, on=True, bri=255) for sid in self.segment_ids])
                    send(prep, capacity)
                sequence = send(body, capacity)
                with self._snapshot_lock:
                    self._dispatch_status = DispatchStatus("accepted", tuple(components), False,
                        segments=self.segment_ids, writes=tuple(writes), binding=self._binding)
                    self._journal_pending = None
                    self._journal_commands = []
                    self._late_results = {}
                # Construct/publish the accepted response within its deadline,
                # before retirement can spend the remaining storage budget.
                # A retirement timeout must not relabel a delivered look.
                frame = complete(sequence) if complete is not None else None
                # Immediate durable retirement avoids restoring a completed
                # spatial run as uncertain. A storage miss cannot reclassify
                # acceptance; _finish_dispatch still fences an expired receipt.
                try:
                    self._save_recovery(deadline)
                except AdapterError:
                    logging.getLogger(__name__).warning("wled-retirement-save-failed light=%s", self.config.light)
                return result("accepted", frame=frame)
        except Exception as error:
            word = error.word if isinstance(error, AdapterError) else "internal"
            if not components:
                components.append("not-sent")
            uncertain = "uncertain" in components
            if uncertain:
                outcome = "uncertain"
            elif "accepted" in components:
                outcome = "accepted" if components.count("accepted") == required_components else "known-partial"
            else:
                outcome = components[-1]
            with self._snapshot_lock:
                if uncertain:
                    self._end_run()
                    self._obs = replace(self._obs, ambiguous=True)
                    self._quarantine = DispatchStatus(outcome, tuple(components), True, self._epoch,
                        self.segment_ids, writes=tuple(writes), binding=self._binding)
                    self._dispatch_status = self._quarantine
                    self._journal_pending = self._quarantine
                else:
                    cancelled = outcome in ("accepted", "known-partial") or not fence()
                    if cancelled and generation == self._generation:
                        self._end_run()
                    self._dispatch_status = DispatchStatus(outcome, tuple(components), cancelled,
                        segments=self.segment_ids, writes=tuple(writes), binding=self._binding)
                    if reading and word == "device-unreachable" and not getattr(error, "skipped", False):
                        self._read_failed("health")
                    if marked:
                        self._journal_pending = None
                        self._journal_commands = []
                        self._late_results = {}
            if uncertain or marked and not self._storage_failed:
                if self.clock().mono < deadline:
                    try:
                        self._save_recovery(deadline)
                    except AdapterError:
                        # The pre-send mark already retains every transmitted
                        # component. Failed bookkeeping cannot erase the real
                        # transport outcome or strand a storage-only refusal.
                        pass
            if uncertain:
                with self._snapshot_lock:
                    late_results = tuple(self._late_results.items())
                for sequence, late_outcome in late_results:
                    self._late_reply(sequence, late_outcome)
            if uncertain:
                word = self.truth().connection["blocked"]
                word = word if word in ("syncing", "sync-unknown") else "ambiguous-command"
                cancelled = True
            elif outcome == "accepted":
                word = "deadline-exceeded" if word in ("stale", "deadline-exceeded") else "internal"
            elif word == "stale":
                word = "deadline-exceeded"
            return result(outcome, error=word, cancelled=cancelled)

    @_mutation()
    def apply_colours(self, frame: ColourFrame, *, context=None):
        deadline = context.deadline
        fence = self._begin(context)
        self._allow()
        _need(isinstance(frame, ColourFrame))
        _settings(frame.settings)
        _need(_number(frame.phase, 0, 1) and frame.phase < 1 and isinstance(frame.samples, tuple)
              and 1 <= len(frame.samples) <= MAX_FRAME_SAMPLES
              and all(hasattr(s, "point") and _colour(s.colour) for s in frame.samples))
        layout = self.read_layout()
        _need(layout.reason != "size-limit", "layout-size-limit")
        _need(layout.reason not in ("not-supported", "invalid-layout"), "unsupported")
        _need(layout.status == "ready" and frame.layout_revision == layout.revision, "cache-stale")
        _need(not self._run_ended, "stale")
        _need([s.point for s in frame.samples] == [p["id"] for p in layout.path["points"]])
        self._publish(frame.samples, frame.settings)  # full bound before I/O
        colours = {s.point: "".join(f"{v:02X}" for v in colour_rgb(s.colour)) for s in frame.samples}
        with self._snapshot_lock:
            _need(self._layout is not None and self._layout.read(self.clock()).revision == layout.revision, "cache-stale")
            plan = deepcopy(self._plan)
        with self._snapshot_lock:
            initial = self._frame is None or not self._frame["samples"]
            brightness_changed = not initial and self._frame["sent"]["brightness"] != frame.settings.brightness
        body = self._pixel_body(colours, plan, initial=initial)
        if initial or brightness_changed:
            body["bri"] = round(frame.settings.brightness*255/100)
        result = self._dispatch(body, fence, deadline, layout_revision=layout.revision,
            complete=lambda write: self._complete(frame.samples, frame.settings, fence, write=write, deadline=deadline))
        return self._finish_dispatch(result, fence)

    @_mutation()
    def play_effect(self, effect, settings, *, context=None):
        deadline = context.deadline
        fence = self._begin(context)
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
        result = self._dispatch(dict(on=True, bri=round(settings.brightness*255/100), seg=segments),
            fence, deadline, effect_id=effect,
            complete=lambda write: self._complete((), settings, fence, effect=ref, write=write, deadline=deadline))
        return self._finish_dispatch(result, fence)

    @_mutation()
    def update_brightness(self, settings, *, context=None):
        deadline = context.deadline
        fence = self._begin(context)
        self._allow()
        _settings(settings)
        _need(self.capabilities().brightness and self._frame is not None and self._frame["sent"]["effect"], "unsupported")
        ref = EffectRef(**self._frame["sent"]["effect"])
        self._publish((), settings, ref)
        result = self._dispatch(dict(bri=round(settings.brightness*255/100),
            seg=[dict(id=sid, bri=255) for sid in self.segment_ids]), fence, deadline,
            effect_id=ref.id, complete=lambda write: self._complete((), settings, fence, effect=ref, write=write, deadline=deadline))
        return self._finish_dispatch(result, fence)

    @_mutation()
    def set_power(self, on, *, colour=None, brightness=200, transition=2, stop=False, brightness_percent=None, context=None):
        deadline = context.deadline
        _need(type(stop) is bool)
        fence = self._begin(context, stop=True)  # A look replaces current output.
        self._allow()
        _need(colour is None or isinstance(colour, Mapping))
        colour = dict(colour) if colour is not None else None
        _need(type(on) is bool and _integer(brightness, 1, 254) and _number(transition, 0, 3600)
              and (colour is None or _colour(colour)))
        segments = []
        for sid in self.segment_ids:
            seg = dict(id=sid, on=on, **(dict(bri=255) if on else {}))
            if on and colour is not None:
                seg["col"] = [list(colour_rgb(colour))]
                seg["fx"] = 0
            if sid in self._owned_freezes:
                seg["frz"] = False
            segments.append(seg)
        _need(brightness_percent is None or _integer(brightness_percent, 1, 100))
        result = self._dispatch(dict(on=on, **(dict(bri=round(brightness*255/254) if brightness_percent is None
                                                         else round(brightness_percent*255/100)) if on else {}),
                            tt=round(transition*10), seg=segments),
                       fence, deadline)
        result = self._finish_dispatch(result, fence)
        with self._snapshot_lock:
            if result.outcome == "accepted" and result.error is None and fence():
                self.cancel()
        return replace(result, cancelled=True)
