"""Socket-free WLED fixtures with a strict, independent runtime write parser.

No service environment, network library, credentials or hardware are accessed.
Wire tables below are synthetic protocol evidence, not installed-firmware proof.
Request details stay in-process; public capture is a minimized operation model.
"""

from copy import deepcopy
from dataclasses import dataclass
import gzip
import re

from service.adapters.base import AdapterConfig, AdapterError, revision
from service.adapters.memory import ManualClock
from service.adapters.wled import WireEvidence, WledAdapter, WledMissingMap, WledNotSent, WledThrottle, WledTransport


# Firmware-shaped gate fixture: WLED 0.15.3 wled_server.cpp's onNotFound /
# handleStaticContent uses gzip HTML, not a JSON error, for missing map files.
# This is the supplied gate's HTML body, not a captured firmware page asset.
MISSING_MAP_PAGE = gzip.compress(b"<!DOCTYPE html><html><body>404 Not Found</body></html>", mtime=0)
MISSING_MAP_RESPONSE = (
    b"HTTP/1.1 404 Not Found\r\nContent-Encoding: gzip\r\nContent-Length: %d\r\nContent-Type: text/html\r\n"
    b"Access-Control-Allow-Origin: *\r\nAccess-Control-Allow-Methods: *\r\nAccess-Control-Allow-Headers: *\r\n"
    b"Connection: close\r\n\r\n" % len(MISSING_MAP_PAGE)) + MISSING_MAP_PAGE


def missing_map(path):
    """Feed the firmware-shaped HTTP answer through the production parser."""
    from service.adapters.wled_io import _HttpAttempt
    class Reply:
        def __init__(self):
            self.remaining = MISSING_MAP_RESPONSE
        def recv(self, size):
            value, self.remaining = self.remaining[:size], self.remaining[size:]
            return value
    attempt = object.__new__(_HttpAttempt)
    attempt.method, attempt.path = "GET", path
    return attempt._response(Reply())


def segment(sid=0, start=0, stop=4, **changes):
    value = dict(id=sid, start=start, stop=stop, startY=0, stopY=1, grp=1,
                 spc=0, of=0, rev=False, mi=False, rY=False, mY=False, tp=False,
                 fx=0, frz=False, on=True, bri=255, col=[[255, 255, 255]])
    value.update(changes)
    return value


@dataclass(frozen=True)
class Event:
    light: str
    operation: str
    at: float
    points: tuple[str, ...] = ()


class WledFake:
    instances = []

    def __init__(self, *, clock=None, light="strip", count=4, segments=None,
                 matrix=None, mapping=None, firmware="0.15.3", expansion=None, chip="esp32"):
        self.instances.append(self)
        self.clock, self.light = clock or ManualClock(), light
        self.info = dict(ver=firmware, arch=chip, live=False, leds=dict(count=count))
        if matrix:
            self.info["leds"]["matrix"] = dict(w=matrix[0], h=matrix[1])
        self.state = dict(on=True, bri=255, ledmap=0, pl=-1, udpn=dict(send=False),
                          seg=deepcopy(segments or [segment(stop=count)]))
        self.mapping = dict(map=list(mapping)) if mapping is not None else None
        self.effects = ["Solid", "Reference", "Reference", "Sweep"]
        self.expansion = deepcopy(expansion)
        self.requests = []  # typed in-process payload checks only, no headers
        self.events = []
        self.pixels = {}
        self.offline = False
        self.fault = None
        self.hook = None
        self._active = False
        self.violations = []
        self.pending_writes = False

    def reject(self, code):
        self.violations.append(code)
        raise AssertionError(code)

    @staticmethod
    def document_usage(body):
        # Independent ArduinoJson-6 zero-copy model: one variant slot for
        # each object member and array entry, plus a conservative root slot.
        todo, slots = [body], 1
        while todo:
            item = todo.pop()
            if isinstance(item, dict):
                slots += len(item)
                todo.extend(item.values())
            elif isinstance(item, list):
                slots += len(item)
                todo.extend(item)
        return slots * 16

    def _expand(self, seg, index):
        if self.expansion is not None:
            return self.expansion[(seg["id"], index)]
        # Native 0.15.3 fixture; derived independently of the contract planner.
        length = seg["stop"]-seg["start"]
        pos = index*(seg["grp"]+seg["spc"])
        if seg["rev"]:
            pos = ((length-1)//2 if seg["mi"] else length-1)-pos
        out = set()
        for step in range(seg["grp"]):
            target = pos-step if seg["rev"] else pos+step
            if not 0 <= target < length:
                continue
            out.add(seg["start"]+(target+seg["of"]) % length)
            if seg["mi"]:
                out.add(seg["start"]+(length-1-target+seg["of"]) % length)
        return tuple(sorted(out))

    def request(self, method, path, body=None, *, deadline, is_current):
        if self._active:
            self.reject("concurrent fake request")
        self._active = True
        try:
            if not is_current() or self.clock().mono >= deadline:
                raise TimeoutError("synthetic deadline")
            self.requests.append((self.clock().mono, method, path, deepcopy(body)))
            if self.hook:
                self.hook(method, path, body)
            if self.offline:
                raise ConnectionError("synthetic unavailable")
            if self.fault == "connect-before-send":
                raise WledNotSent()
            if self.fault == "throttle":
                raise WledThrottle(2)
            if method == "GET" and body is None:
                if re.fullmatch(r"/ledmap(?:[1-9][0-9]{0,2})?\.json", path) and self.mapping is None:
                    self.events.append(Event(self.light, "read", self.clock().mono))
                    return missing_map(path)
                data = {"/json/info": self.info, "/json/state": self.state,
                        "/json/si": dict(info=self.info, state=self.state),
                        "/json/eff": self.effects, "/ledmap.json": self.mapping,
                        "/ledmap1.json": self.mapping}.get(path)
                if data is None:
                    self.reject("fake rejects endpoint")
                self.events.append(Event(self.light, "read", self.clock().mono))
                return deepcopy(data)
            if method != "POST" or path != "/json/state":
                self.reject("fake rejects endpoint")
            if self.fault in ("reject-buffer", "reject-json"):
                return {"error": 3 if self.fault == "reject-buffer" else 9}
            arch = self.info.get("arch", "")
            limit = 24576 if arch == "ESP32-S2" else 32767 if arch.upper().startswith("ESP32") else 10240
            if self.document_usage(body) > limit:
                self.reject("fake rejects document capacity")
            if self.fault == "timeout-before-write":
                raise TimeoutError("synthetic uncertain command")
            self._write(body)
            if self.fault == "timeout-after-write":
                raise TimeoutError("synthetic uncertain command")
            return {"success": True}
        finally:
            self._active = False

    def _write(self, body):
        # Deliberately independent of the adapter's allowlist implementation.
        if (not isinstance(body, dict) or set(body)-{"on", "bri", "tt", "seg"}
                or not isinstance(body.get("seg"), list) or not body["seg"]):
            self.reject("fake rejects state keys")
        if ("on" in body and type(body["on"]) is not bool
                or "bri" in body and (type(body["bri"]) is not int or not 1 <= body["bri"] <= 255)
                or "tt" in body and (type(body["tt"]) is not int or not 0 <= body["tt"] <= 36000)):
            self.reject("fake rejects state values")
        by_id = {seg["id"]: seg for seg in self.state["seg"]}
        # json.cpp deserializeState: a nonzero root bri implicitly powers on,
        # even without an on key. Model this before segments (power-up unfreezes).
        on = body.get("on", True if "bri" in body else self.state["on"])
        if on and not self.state["on"]:
            for seg in by_id.values():
                seg["frz"] = False
        if (any(not isinstance(s, dict) for s in body["seg"])
                or len(body["seg"]) != len(by_id)
                or set(s.get("id") for s in body["seg"]) != set(by_id)):
            self.reject("fake rejects segment membership")
        for command in body["seg"]:
            if set(command)-{"id", "on", "bri", "fx", "col", "frz", "i"}:
                self.reject("fake rejects segment keys")
            if type(command.get("id")) is not int:
                self.reject("fake rejects segment id")
            if command.get("frz", False) is not False:
                self.reject("fake rejects freeze override")
            if ("on" in command and type(command["on"]) is not bool
                    or "bri" in command and (type(command["bri"]) is not int or not 1 <= command["bri"] <= 255)
                    or "fx" in command and (type(command["fx"]) is not int or not 0 <= command["fx"] < len(self.effects))):
                self.reject("fake rejects segment values")
            if "col" in command:
                colour = command["col"]
                if (not isinstance(colour, list) or len(colour) != 1 or not isinstance(colour[0], list)
                        or len(colour[0]) != 3 or any(type(v) is not int or not 0 <= v <= 255 for v in colour[0])):
                    self.reject("fake rejects colour data")
            seg = by_id[command["id"]]
            if "i" in command:
                if "col" in command or "fx" in command or "frz" in command:
                    self.reject("fake rejects mixed pixel command")
                if (not isinstance(command["i"], list) or not command["i"] or len(command["i"]) % 2
                        or len(set(command["i"][::2])) != len(command["i"][::2])):
                    self.reject("fake rejects pixel shape")
                for index, colour in zip(command["i"][::2], command["i"][1::2]):
                    if (type(index) is not int or not 0 <= index <= 65534
                            or not isinstance(colour, str) or not re.fullmatch("[0-9A-F]{6}", colour)):
                        self.reject("fake rejects pixel data")
                    for target in self._expand(seg, index):
                        self.pixels[target] = tuple(bytes.fromhex(colour))
                seg["frz"] = True
                operation = "colour"
            elif "fx" in command:
                operation = "effect" if command["fx"] else "colour"
            else:
                operation = "colour" if command.get("on") else "off"
            previous_colours = deepcopy(seg["col"])
            seg.update(deepcopy({k: v for k, v in command.items() if k != "i"}))
            if "col" in command:
                seg["col"] = deepcopy(command["col"]) + previous_colours[len(command["col"]):]
            # Contract writes cover the complete bound segment. Capture each
            # logical emitting group, including mirrored groups and map gaps,
            # rather than collapsing a whole strip to its first point.
            matrix = self.info["leds"].get("matrix")
            occupied = seg["stop"] - seg["start"]
            if matrix:
                occupied = sum(self.mapping is None or self.mapping["map"][y*matrix["w"]+x] != -1
                    for y in range(seg["startY"], seg["stopY"])
                    for x in range(seg["start"], seg["stop"]))
            groups = (occupied + seg["grp"] + seg["spc"] - 1) // (seg["grp"] + seg["spc"])
            count = (groups + 1) // 2 if seg["mi"] else groups
            self.events.append(Event(self.light, operation, self.clock().mono,
                                     tuple(f"seg:{seg['id']}:{i}" for i in range(count))))
        self.state.update({k: v for k, v in body.items() if k in ("on", "bri")})
        self.state["on"] = on

    def transport(self, **kwargs):
        kwargs.setdefault("writes_settled", lambda writes: not self._active and not self.pending_writes)
        kwargs.setdefault("build_firmware", self.info["ver"])
        return WledTransport(self.request, clock=self.clock, wait=self.clock.advance, **kwargs)

    def adapter(self, *, listed_only=False, evidence=None, quarantine=None, **transport_options):
        return WledAdapter(AdapterConfig(self.light, "wled", listed_only=listed_only),
                           transport=self.transport(**transport_options),
                           segment_ids=tuple(s["id"] for s in self.state["seg"]), evidence=evidence,
                           quarantine=quarantine)

    def capture(self):
        from dataclasses import asdict
        return dict(events=[dict(asdict(event), points=list(event.points)) for event in self.events])


def grouped_strip(clock=None):
    return WledFake(clock=clock, count=11,
                    segments=[segment(stop=11, grp=2, spc=1, mi=True)])


def matrix_fixture(clock=None):
    """Two disjoint synthetic segments, serpentine wiring and two map gaps.

    Segment 0 is reversed; segment 2 groups, spaces and mirrors the occupied
    traversal. The tables establish a synthetic firmware interpretation only.
    Nothing here enables arbitrary real 2D group/mirror layouts.
    """
    expansion = {(0, 0): (1,), (0, 1): (0,), (0, 2): (5,),
                 (0, 3): (6,), (0, 5): (7,), (2, 0): (2, 4, 8, 9)}
    fake = WledFake(clock=clock, count=12, firmware="fixture-2d-v1", matrix=(4, 3),
                    mapping=[0, 1, -1, 2, 6, 5, 4, 3, 7, -1, 8, 9], expansion=expansion,
                    segments=[segment(stop=2, stopY=3, rev=True),
                              segment(2, 2, 4, stopY=3, grp=2, spc=1, mi=True, fx=3)])
    geometry = dict(type="wled", led_count=12,
                    matrix=dict(width=4, height=3, map=fake.mapping["map"], source="ledmap"), segments=[
                        dict(id=0, start=0, stop=2, start_y=0, stop_y=3, grouping=1, spacing=0,
                             offset=0, reverse=True, mirror=False, reverse_y=False, mirror_y=False, transpose=False),
                        dict(id=2, start=2, stop=4, start_y=0, stop_y=3, grouping=2, spacing=1,
                             offset=0, reverse=False, mirror=True, reverse_y=False, mirror_y=False, transpose=False)])
    evidence = WireEvidence(fake.info["ver"], revision(geometry),
                            tuple((sid, index, addresses) for (sid, index), addresses in expansion.items()))
    return fake, evidence
