"""In-process CLIP v2 bridge. No sockets, credentials, files or LAN discovery.

Synthetic resources exercise the production Hue adapter/validators. This sink
is NOT a DTLS implementation or evidence that a real bridge rejects busy claims.
Only fixed, typed, nonsecret commands and public local points are captured.
"""

from copy import deepcopy
from dataclasses import dataclass

from service.adapters.base import AdapterConfig, AdapterError
from service.adapters.hue import ClipReply, HueAdapter, HueBinding, HueBridge, HueElement, HueHTTPS
from service.adapters.memory import Capture, ManualClock


def resource_id(number):
    return f"00000000-0000-0000-0000-{number:012x}"


def ref(kind, number):
    return dict(rtype=kind, rid=resource_id(number))


def fixture():
    elements = tuple(HueElement(i, name, kind, role, resource_id(100 + i),
                                resource_id(200 + i), resource_id(300 + i))
                     for i, (name, kind, role) in enumerate((
                         ("Strip", "strip-segment", "strip"),
                         ("Bar", "play-bar", "bottom"), ("Lamp", "bulb", "outer"))))
    wire_ids = (11, 3, 200, 7, 18, 22)
    positions = ((0, 0, -1), (0, 0, 0), (1, 0, 0), (1, 0, -1),
                 (.5, .2, -.9), (1.5, 9, -.5))
    channels = [dict(channel_id=wire, position=dict(zip(("x", "y", "z"), xyz)), members=[
        dict(service=ref("entertainment", 100 + (0 if i < 4 else i - 3)), index=i if i < 4 else 0)])
                for i, (wire, xyz) in enumerate(zip(wire_ids, positions))]
    area = dict(id=resource_id(1), type="entertainment_configuration", status="inactive",
                configuration_type="screen", channels=channels[::-1])
    lights = [dict(id=e.light, type="light", owner=dict(rtype="device", rid=e.device),
                   on=dict(on=True), dimming=dict(brightness=80),
                   color=dict(xy=dict(x=.3, y=.3)), color_temperature=dict(mirek=370)) for e in elements]
    services = [dict(id=e.service, type="entertainment", owner=dict(rtype="device", rid=e.device),
                     renderer=True, renderer_reference=dict(rtype="light", rid=e.light),
                     segments=dict(segments=[dict(start=i * 3, length=3) for i in range(4 if e.id == 0 else 1)]))
                for e in elements]
    devices = [dict(id=e.device, type="device", services=[dict(rtype="light", rid=e.light),
                dict(rtype="entertainment", rid=e.service)]) for e in elements]
    # An overlapping area is guarded, but never owned/driven by this logical light.
    overlap = dict(id=resource_id(2), type="entertainment_configuration", status="inactive",
                   channels=deepcopy(channels[:1]))
    unrelated = dict(id=resource_id(3), type="entertainment_configuration", status="inactive",
                     channels=[dict(channel_id=0, members=[dict(service=ref("entertainment", 999), index=0)],
                                    position=dict(x=0, y=0, z=0))])
    binding = HueBinding(resource_id(1), elements, tuple(zip(wire_ids, range(6))), (0, 1, 2, 3))
    return binding, dict(light=lights, device=devices, entertainment=services,
                         entertainment_configuration=[area, overlap, unrelated])


@dataclass(frozen=True)
class Call:
    kind: str
    at: float


@dataclass(frozen=True)
class LightCommand:
    element: int
    fields: dict


@dataclass(frozen=True)
class StreamCommand:
    channels: tuple
    brightness: int


class HueBridgeFake:
    # These attestations apply ONLY to this fake's atomic model, never hardware.
    reviewed_nonstealing = reviewed_codec = True

    def __init__(self, clock=None, *, authorized=True):
        self.clock = clock or ManualClock()
        self.binding, self.resources = fixture()
        self.authorized, self.button = authorized, False
        self.offline = self.unauthorized = False
        self.claim_race = False
        self.throttle = None
        self.timeout_after_write = self.timeout_before_write = False
        self.before_request = self.after_request = self.before_send = None
        self.claim_verifiable = True
        self.calls, self.events, self.commands, self.frames = [], [], [], []
        self.inflight = self.max_inflight = 0
        self._event_counter, self._owned = 0, False
        self._synthetic_app = "synthetic-test-only"
        self._synthetic_client = "00" * 16

    def _record(self, kind, points=(), *, operation=None):
        self.calls.append(Call(kind, self.clock().mono))
        operation = operation or {"light": "colour", "pair": "read", "stream": "colour"}.get(kind, kind)
        self.events.append(Capture("area", operation, self.clock().mono, tuple(points)))

    def area(self, number=1):
        return next(a for a in self.resources["entertainment_configuration"] if a["id"] == resource_id(number))

    def add_disjoint_area(self):
        binding, resources = fixture()
        # A second configured area shares the bridge but has separate outputs.
        def remap(value):
            if isinstance(value, dict):
                return {k: remap(v) for k, v in value.items()}
            if isinstance(value, list):
                return [remap(v) for v in value]
            if isinstance(value, str) and value.startswith("00000000-0000-0000-0000-"):
                return resource_id(int(value.rsplit("-", 1)[1], 16) + 1000)
            return value
        for kind, items in resources.items():
            self.resources[kind].extend(remap(items))
        elements = tuple(HueElement(e.id, e.name, e.kind, e.path_role, remap(e.service),
                                    remap(e.light), remap(e.device)) for e in binding.elements)
        return HueBinding(remap(binding.area), elements, binding.channels, binding.strip_order)

    def external(self, number=1):
        self.area(number).update(status="active", active_streamer=ref("auth_v1", 701))
        if number == 1:
            self._owned = False

    def idle(self, number=1):
        self.area(number)["status"] = "inactive"
        self.area(number).pop("active_streamer", None)

    def event(self, bridge, update, *, kind="update"):
        self._event_counter += 1
        bridge.ingest_event(str(self._event_counter), [dict(type=kind, data=[deepcopy(update)])])

    def request(self, method, path, body=None, *, timeout=2, application_key=None):
        if not HueHTTPS._allowed(method, path, body):
            raise AdapterError("unsupported")
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        try:
            if self.before_request:
                self.before_request(method, path)
            if self.offline:
                raise OSError("synthetic transport failure")
            kind = "pair" if method == "POST" else "light" if method == "PUT" else "read"
            self._record(kind, operation="off" if method == "PUT" and body.get("on", {}).get("on") is False else None)
            if self.throttle is not None:
                delay, self.throttle = self.throttle, None
                return ClipReply(429, None, delay)
            if method == "POST":
                if not self.button:
                    result = [dict(error=dict(type=101))]
                else:
                    result = [dict(success=dict(username=self._synthetic_app, clientkey=self._synthetic_client))]
                return ClipReply(200, result)
            if self.unauthorized or not (self.authorized or application_key == self._synthetic_app):
                return ClipReply(401, None)
            if method == "GET":
                result = ClipReply(200, dict(errors=[], data=deepcopy(self.resources[path.rsplit("/", 1)[1]])))
            else:
                if self.timeout_before_write:
                    raise TimeoutError("synthetic uncertain write")
                identity = path.rsplit("/", 1)[1]
                allowed = {e.light: e.id for e in self.binding.elements}
                if identity not in allowed or body.keys() - {"on", "dimming", "dynamics", "color", "color_temperature"}:
                    raise AdapterError("unsupported")
                self.commands.append(LightCommand(allowed[identity], deepcopy(body)))
                if self.timeout_after_write:
                    raise TimeoutError("synthetic uncertain write")
                result = ClipReply(200, dict(errors=[], data=[]))
            if self.after_request:
                self.after_request(method, path)
            return result
        finally:
            self.inflight -= 1

    def store(self, owner, material, *, deadline, is_current):
        # Assert custody/fences without retaining, returning or printing key bytes.
        if not material or not is_current() or self.clock().mono >= deadline:
            return False
        self.authorized = True
        return True

    def claim_if_idle(self, area, *, timeout):
        self._record("claim")
        if self.claim_race:
            self.external()
        if area != self.binding.area or self.area()["status"] == "active":
            return False
        self._owned = True
        self.area().update(status="active", active_streamer=ref("auth_v1", 700))
        return True

    def owns(self, area, streamer):
        return (self.claim_verifiable and self._owned and area == self.binding.area
                and streamer == ref("auth_v1", 700))

    def send(self, area, channels, *, brightness, timeout):
        if self.before_send:
            self.before_send()
        if (not self.owns(area, self.area().get("active_streamer"))
                or {wire for wire, _ in channels} != set(dict(self.binding.channels))
                or len(channels) != len(self.binding.channels)):
            return False
        self._record("stream", [f"channel:{dict(self.binding.channels)[wire]}" for wire, _ in channels])
        self.frames.append(StreamCommand(deepcopy(channels), brightness))
        return True

    def release_if_owned(self, area, *, timeout):
        if not self.owns(area, self.area().get("active_streamer")):
            return False
        self._record("release")
        self.idle()
        self._owned = False
        return True

    def cancel(self, area):
        # Local cancellation NEVER changes a bridge's active status/streamer.
        pass

    def events(self, *, timeout):
        return iter(())


def make_hue(clock=None, listed_only=False, *, authorized=True, reviewed=True, store=None,
             is_current=lambda: True):
    clock = clock or ManualClock()
    fake = HueBridgeFake(clock, authorized=authorized)
    bridge = HueBridge(fake, clock=clock, wait=clock.advance, store=store or fake.store,
                       stream=fake if reviewed else None)
    adapter = HueAdapter(AdapterConfig("area", "hue", listed_only=listed_only), bridge=bridge,
                         binding=fake.binding, is_current=is_current)
    return adapter, fake, bridge
