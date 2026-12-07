"""In-process SKY firmware/transport double; no sockets, discovery or real keys.

No headers, keys, identifiers or raw payloads are captured. Typed commands and
packets are inspectable only in-process; this is not a public fake HTTP route.
"""

from copy import deepcopy
from dataclasses import dataclass
import hashlib
import socket
import struct
import threading

from service.adapters.lametric_sky import Reply, START_BODY


@dataclass(frozen=True)
class Command:
    operation: str
    at: float
    brightness: int | None = None


class FakeWire:
    def __init__(self):
        self.closed = False
        self.events = []
        self.woken = threading.Event()
        self.linger = (0, 0)

    def setsockopt(self, level, option, value):
        assert (level, option) == (socket.SOL_SOCKET, socket.SO_LINGER)
        self.linger = struct.unpack("ii", value)
        assert self.linger in ((1, 0), (0, 0))
        self.events.append(("linger", threading.get_ident()))

    def shutdown(self, direction):
        assert direction == socket.SHUT_RD
        self.events.append(("shutdown-rd", threading.get_ident()))
        self.woken.set()

    def getsockopt(self, level, option, size):
        assert (level, option, size) == (socket.SOL_SOCKET, socket.SO_LINGER, struct.calcsize("ii"))
        return struct.pack("ii", *self.linger)

    def close(self):
        self.events.append(("close", threading.get_ident()))
        self.closed = True

    def fileno(self):
        return -1 if self.closed else 99


def stream_fixture(*, width=32, height=8, status="standby"):
    """Synthetic firmware shape, including unused triangle/features metadata."""
    return {"canvas": {"pixel": {"size": {"width": width, "height": height}},
                       "triangle": {"size": {"width": 45, "height": 22}}},
            "features": [], "port": 9999, "protocol": "lmsp", "status": status, "version": "1.0"}


class SkyFake:
    def __init__(self, clock, *, idle_status="standby"):
        assert idle_status in ("standby", "stopped")
        self.idle_status = idle_status
        self.clock = clock
        self.fingerprint = hashlib.sha256(b"TEST ONLY SYNTHETIC SKY CERTIFICATE").hexdigest()
        self.model = "sa5"
        self.display = {"brightness": 67, "brightness_mode": "manual",
                        "brightness_range": {"min": 1, "max": 100}}
        self.stream = stream_fixture(width=2, height=2, status=idle_status)
        self.session = "00112233445566778899aabbccddeeff"
        self.commands = []
        self.packets = []
        self.wires = []
        self.fault = None
        self.fault_operation = None
        self.entered = threading.Event()
        self.release = threading.Event()
        self.complete = threading.Event()
        self.udp_ok = True
        self.display_writes_effective = True

    def run(self, exchange, method, path, body, secret, pin, timeout):
        wire = FakeWire()
        self.wires.append(wire)
        exchange.attach(wire)
        if pin is not None and pin != self.fingerprint:
            from service.adapters.base import AdapterError
            raise AdapterError("not-paired")
        operation = {"/api/v2/device": "device", "/api/v2/device/display": "display",
                     "/api/v2/device/stream": "stream", "/api/v2/device/stream/start": "start",
                     "/api/v2/device/stream/stop": "stop"}[path]
        operation = ("read-" if method == "GET" else "write-") + operation
        fault = self.fault if self.fault_operation in (None, operation) else None
        if fault == "before-send":
            raise OSError("synthetic transport failure")
        if not exchange.permitted():
            from service.adapters.base import AdapterError
            raise AdapterError("deadline-exceeded")
        exchange.transmitted = True
        self.commands.append(Command(operation, self.clock().mono,
                                     body.get("brightness") if body else None))
        if fault == "unauthorized":
            return Reply(401, {"errors": [{"message": "synthetic denied"}]}, self.fingerprint)
        if fault == "forbidden":
            return Reply(403, None, self.fingerprint)
        if fault == "redirect":
            return Reply(302, None, self.fingerprint)
        if fault == "throttle":
            return Reply(429, None, self.fingerprint, 12)
        if method == "GET":
            value = {"device": {"model": self.model}, "display": self.display, "stream": self.stream}[
                operation.removeprefix("read-")]
        elif operation == "write-start":
            assert body == START_BODY
            self.stream["status"] = "receiving"
            value = {"success": {"path": path, "data": {"canvas": {"fill_type": "scale", "render_mode": "pixel"},
                     "port": self.stream["port"], "session_id": self.session, "status": "receiving"}}}
        elif operation == "write-stop":
            self.stream["status"] = self.idle_status
            value = {"success": {"path": path, "data": {"status": self.idle_status}}}
        else:
            assert body.keys() == {"brightness", "brightness_mode"}
            if self.display_writes_effective:
                self.display.update(body)
            value = {"success": {"path": path, "data": deepcopy(self.display)}}
        if fault in ("wait", "late"):
            self.entered.set()
            # Abort's SHUT_RD must wake the request thread; abort never closes it.
            while not self.release.wait(.005):
                if wire.woken.is_set():
                    raise OSError("synthetic aborted request")
        if fault == "after-send":
            raise OSError("synthetic lost reply")
        if fault == "malformed":
            return Reply(200, {"success": "invalid"}, self.fingerprint)
        self.complete.set()
        return Reply(200, deepcopy(value), self.fingerprint)

    def send(self, port, packet):
        assert port == self.stream["port"]
        if self.udp_ok:
            self.packets.append((self.clock().mono, bytes(packet)))
        return self.udp_ok
