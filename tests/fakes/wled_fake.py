"""Socket-free WLED fixtures with a strict, independent runtime write parser.

No service environment, network library, credentials or hardware are accessed.
Wire tables below are synthetic protocol evidence, not installed-firmware proof.
Request details stay in-process; public capture is a minimized operation model.
"""

from copy import deepcopy
from dataclasses import dataclass

from service.adapters.base import AdapterConfig, AdapterError, revision
from service.adapters.memory import ManualClock
from service.adapters.wled import WireEvidence, WledAdapter, WledMissingMap, WledThrottle, WledTransport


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
    def __init__(self, *, clock=None, light="strip", count=4, segments=None,
                 matrix=None, mapping=None, firmware="0.15.3", expansion=None):
        self.clock, self.light = clock or ManualClock(), light
        self.info = dict(ver=firmware, live=False, leds=dict(count=count))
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
            raise RuntimeError("concurrent fake request")
        self._active = True
        try:
            if not is_current() or self.clock().mono >= deadline:
                raise TimeoutError("synthetic deadline")
            self.requests.append((self.clock().mono, method, path, deepcopy(body)))
            if self.hook:
                self.hook(method, path, body)
            if self.offline:
                raise ConnectionError("synthetic unavailable")
            if self.fault == "throttle":
                raise WledThrottle(2)
            if method == "GET" and body is None:
                if path in ("/ledmap.json", "/ledmap1.json") and self.mapping is None:
                    self.events.append(Event(self.light, "read", self.clock().mono))
                    raise WledMissingMap()
                data = {"/json/info": self.info, "/json/state": self.state,
                        "/json/eff": self.effects, "/ledmap.json": self.mapping,
                        "/ledmap1.json": self.mapping}.get(path)
                if data is None:
                    raise AssertionError("fake rejects endpoint")
                self.events.append(Event(self.light, "read", self.clock().mono))
                return deepcopy(data)
            if method != "POST" or path != "/json/state":
                raise AssertionError("fake rejects endpoint")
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
            raise AssertionError("fake rejects state keys")
        by_id = {seg["id"]: seg for seg in self.state["seg"]}
        if set(s.get("id") for s in body["seg"]) != set(by_id):
            raise AssertionError("fake rejects segment membership")
        for command in body["seg"]:
            if set(command)-{"id", "on", "bri", "fx", "col", "frz", "i"}:
                raise AssertionError("fake rejects segment keys")
            if command.get("frz", False) is not False:
                raise AssertionError("fake rejects freeze override")
            seg = by_id[command["id"]]
            if "i" in command:
                if "col" in command or "fx" in command:
                    raise AssertionError("fake rejects mixed pixel command")
                for index, colour in zip(command["i"][::2], command["i"][1::2]):
                    if type(index) is not int or not isinstance(colour, str) or len(colour) != 6:
                        raise AssertionError("fake rejects pixel data")
                    for target in self._expand(seg, index):
                        self.pixels[target] = tuple(bytes.fromhex(colour))
                seg["frz"] = True
                operation = "colour"
            elif "fx" in command:
                operation = "effect" if command["fx"] else "colour"
            else:
                operation = "colour" if command.get("on") else "off"
            seg.update(deepcopy({k: v for k, v in command.items() if k != "i"}))
            self.events.append(Event(self.light, operation, self.clock().mono,
                                     (f"seg:{seg['id']}:0",)))
        self.state.update({k: v for k, v in body.items() if k in ("on", "bri")})

    def transport(self, **kwargs):
        return WledTransport(self.request, clock=self.clock, wait=self.clock.advance, **kwargs)

    def adapter(self, *, listed_only=False, evidence=None, **transport_options):
        return WledAdapter(AdapterConfig(self.light, "wled", listed_only=listed_only),
                           transport=self.transport(**transport_options),
                           segment_ids=tuple(s["id"] for s in self.state["seg"]), evidence=evidence)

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
