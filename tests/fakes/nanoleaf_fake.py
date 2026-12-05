"""Strict in-process Canvas fixture. No sockets, disk credentials or LAN access.

Synthetic Cartesian layout with CCW panel angles and clockwise global rotation:
panel 11 is an emitting master control square, panel 12 a square; the optional
third square makes an irregular staggered layout. Default sideLength=0 models
firmware >=5; explicit zero=False models the legacy 100-unit Canvas field.
Only typed, nonsecret commands are captured. Authentication traffic is counted,
never recorded. This fixture establishes no installed-firmware interoperability.
"""

from copy import deepcopy
from dataclasses import dataclass
import json

from service.adapters.base import AdapterError
from service.adapters.nanoleaf import AbortEvidence, HTTPReply, TransportFailure


class MemoryJournal:
    """Simulates a durable coordinator journal across adapter reconstruction."""
    def __init__(self):
        self.value = None

    def load(self):
        return deepcopy(self.value)

    def save(self, value):
        self.value = deepcopy(value)
        return True


class CompletedRequest:
    def __init__(self, request):
        self.reply, self.error = None, None
        try:
            self.reply = request()
        except Exception as error:
            self.error = error

    def wait(self, timeout):
        if self.error is not None:
            raise self.error
        return self.reply

    def abort(self):
        return AbortEvidence(True, True, True, True)


def canvas_layout(*, irregular=False, zero=True):
    panels = [dict(panelId=11, x=0, y=0, o=0, shapeType=3),
              dict(panelId=12, x=0, y=-100, o=0, shapeType=2)]
    if irregular:
        panels.append(dict(panelId=19, x=150, y=-100, o=90, shapeType=4))
    return dict(layout=dict(numPanels=len(panels), sideLength=0 if zero else 100,
                            positionData=panels),
                globalOrientation=dict(value=90 if irregular else 0))


@dataclass(frozen=True)
class Command:
    operation: str
    at: float
    points: tuple[str, ...] = ()
    fields: tuple = ()


class NanoleafFake:
    recovery_capable = True

    def __init__(self, clock, *, authorized=True, irregular=False, zero=True):
        self.clock = clock
        self.layout = canvas_layout(irregular=irregular, zero=zero)
        self.state = dict(on=dict(value=True), brightness=dict(value=100), colorMode="hs",
                          hue=dict(value=0), sat=dict(value=100), ct=dict(value=3000))
        self.effects = ["Reference", "Second"]
        self.current = "*Solid*"
        self._credential = b"synthetic-fixture-only"
        self._authorized = authorized
        self._button_until = float("-inf")
        self.auth_requests = 0
        self.commands = []
        self.requests = []  # closed method/resource names, never URLs/headers
        self.fault = None
        self.before = self.after = None
        self.raw_reply = None
        self.reply_status = None
        self.retry_after = None
        self._active = False
        self.max_in_flight = 0
        self.settled = True
        self.barriers = []
        self.recovery_store = MemoryJournal()

    def begin_request(self, method, resource, **kwargs):
        return CompletedRequest(lambda: self.request(method, resource, **kwargs))

    def reconciliation_barrier(self, through, *, timeout, is_current):
        # Synthetic synchronous fixture only. No installed-firmware claim.
        self.barriers.append(through)
        return self.settled and is_current()

    def load(self):
        return self._credential if self._authorized else None

    def button(self):
        self._button_until = self.clock().mono + 30

    def _reply(self, value=None, status=200):
        body = b"" if status in (400, 401, 403, 404) else json.dumps(
            value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return HTTPReply(status, body, controller_response=True)

    def request(self, method, resource, *, credential, body, timeout, is_current):
        if self._active:
            raise AssertionError("overlapping controller requests")
        self._active = True
        self.max_in_flight = 1
        try:
            if self.before:
                callback, self.before = self.before, None
                callback(method, resource)
            if not is_current():
                raise AdapterError("deadline-exceeded")
            if timeout <= 0:
                raise AssertionError("unbounded request")
            if self.fault == "offline":
                raise TransportFailure(may_have_sent=False)
            if self.fault == "timeout-before-write" and method == "PUT":
                raise TransportFailure(may_have_sent=False)
            if method == "POST" and resource == "/api/v1/new":
                if credential is not None or body is not None:
                    raise AssertionError("invalid authorization request")
                self.auth_requests += 1
                if self.clock().mono >= self._button_until:
                    return self._reply(status=403)
                self._authorized = True
                reply = self._reply(dict(auth_token=self._credential.decode("ascii")))
            else:
                allowed = {("GET", "/state"), ("GET", "/panelLayout"), ("GET", "/effects"),
                           ("GET", "/effects/select"), ("PUT", "/state"), ("PUT", "/effects")}
                if (method, resource) not in allowed:
                    raise AssertionError("forbidden controller operation")
                self.requests.append((method, resource, self.clock().mono))
                if self.fault == "unauthorized" or not self._authorized or credential != self._credential:
                    return self._reply(status=401)
                if self.reply_status:
                    return HTTPReply(self.reply_status, b"", self.retry_after, controller_response=True)
                if self.raw_reply is not None:
                    return HTTPReply(200, self.raw_reply, controller_response=True)
                if method == "GET":
                    if body is not None:
                        raise AssertionError("GET body")
                    value = {"/state": self.state, "/panelLayout": self.layout,
                             "/effects": dict(effectsList=self.effects, select=self.current),
                             "/effects/select": self.current}[resource]
                    reply = self._reply(deepcopy(value))
                elif resource == "/state":
                    self._state(body)
                    reply = HTTPReply(204, controller_response=True)
                else:
                    self._effect(body)
                    reply = HTTPReply(204, controller_response=True)
            if self.after:
                callback, self.after = self.after, None
                callback(method, resource)
            if self.fault == "timeout-after-write" and method == "PUT":
                raise TimeoutError("synthetic uncertain response")
            return reply
        finally:
            self._active = False

    def _state(self, body):
        if not isinstance(body, dict) or not body or body.keys() - {"on", "brightness"}:
            raise AssertionError("forbidden state write")
        for key, value in body.items():
            if not isinstance(value, dict) or value.keys() - {"value", "duration"} or "value" not in value:
                raise AssertionError("invalid state field")
            v = value["value"]
            if key == "on":
                if type(v) is not bool or value.keys() != {"value"}:
                    raise AssertionError("invalid on/off")
            elif type(v) is not int or not 1 <= v <= 100:
                raise AssertionError("invalid native state range")
            if "duration" in value and (key != "brightness" or type(value["duration"]) is not int
                                         or not 0 <= value["duration"] <= 3600):
                raise AssertionError("invented native fade")
        self.state.update(deepcopy(body))
        self.commands.append(Command("colour" if body.get("on", {}).get("value", True) else "off",
                                     self.clock().mono, fields=tuple((key, tuple(sorted(value.items())))
                                                                  for key, value in sorted(body.items()))))

    def _effect(self, body):
        if isinstance(body, dict) and body.keys() == {"select"}:
            if body["select"] not in self.effects:
                raise AssertionError("unlisted effect selector")
            self.current = body["select"]
            self.commands.append(Command("effect", self.clock().mono, fields=(body["select"],)))
            return
        if not isinstance(body, dict) or body.keys() != {"write"}:
            raise AssertionError("forbidden effect operation")
        write = body["write"]
        expected = dict(command="display", animType="static", loop=False, palette=[], colorType="HSB")
        if (not isinstance(write, dict) or write.keys() != expected.keys() | {"animData"}
                or any(write[key] != value for key, value in expected.items())
                or type(write["loop"]) is not bool or not isinstance(write["animData"], str)):
            raise AssertionError("persistent or unsupported effect command")
        words = write["animData"].split(" ")
        if any(not word.isascii() or not word.isdecimal() or str(int(word)) != word for word in words):
            raise AssertionError("noncanonical bulk integers")
        data = [int(word) for word in words]
        if not data or data[0] < 1 or len(data) != 1 + data[0] * 7:
            raise AssertionError("invalid bulk tuple count")
        panels = sorted(row["panelId"] for row in self.layout["layout"]["positionData"]
                        if row["shapeType"] in (2, 3, 4))
        ids, rgb = [], []
        for i in range(1, len(data), 7):
            pid, count, r, g, b, white, transition = data[i:i+7]
            if count != 1 or white != 0 or transition != 0 or any(not 0 <= v <= 255 for v in (r, g, b)):
                raise AssertionError("invalid static tuple")
            ids.append(pid)
            rgb.append((pid, r, g, b))
        if ids != panels:
            raise AssertionError("partial or unreviewed output set")
        self.current = "*Static*"
        self.commands.append(Command("colour", self.clock().mono,
                                     tuple(f"panel:{pid}" for pid in ids), tuple(rgb)))
