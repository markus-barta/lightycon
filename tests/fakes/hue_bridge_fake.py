"""In-process CLIP v2 bridge. No sockets, credentials, files or LAN discovery.

Synthetic resources exercise the production Hue adapter/validators. This sink
is NOT a DTLS implementation or evidence that a real bridge rejects busy claims.
Only fixed, typed, nonsecret commands and public local points are captured.
"""

from copy import deepcopy
from dataclasses import dataclass
import io
from pathlib import Path
import ssl
import subprocess
import tempfile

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


class EventCapture(list):
    """Keep public command captures separate from the injected SSE source."""

    source = None

    def __call__(self, **kwargs):
        return iter(()) if self.source is None else iter(self.source(**kwargs))


class HueBridgeFake:
    # These attestations apply ONLY to this fake's atomic model, never hardware.
    reviewed_nonstealing = reviewed_codec = True

    def __init__(self, clock=None, *, authorized=True):
        self.clock = clock or ManualClock()
        self.binding, self.resources = fixture()
        self.bindings = [self.binding]
        self.authorized, self.button = authorized, False
        self.offline = self.unauthorized = False
        self.claim_race = False
        self.throttle = None
        self.timeout_after_write = self.timeout_before_write = False
        self.write_reply = None
        self.ordering_proven = True
        self.latency = 0
        self.timeouts = []
        self.before_request = self.after_request = self.before_send = None
        self.claim_verifiable = True
        self.calls, self.events, self.commands, self.frames = [], EventCapture(), [], []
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
        second = HueBinding(remap(binding.area), elements, binding.channels, binding.strip_order)
        self.bindings.append(second)
        return second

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
                raise AdapterError("device-unreachable")  # failure before send
            self.timeouts.append(timeout)
            kind = "pair" if method == "POST" else "light" if method == "PUT" else "read"
            self._record(kind, operation="off" if method == "PUT" and body.get("on", {}).get("on") is False else None)
            if self.latency:
                self.clock.advance(min(timeout, self.latency))
                if self.latency >= timeout:
                    raise AdapterError("ambiguous-command" if method == "PUT" else "device-unreachable")
            if self.throttle is not None:
                delay, self.throttle = self.throttle, None
                return ClipReply(429, dict(errors=[dict(description="synthetic rate refusal")], data=[]), delay)
            if method == "POST":
                if not self.button:
                    result = [dict(error=dict(type=101))]
                else:
                    result = [dict(success=dict(username=self._synthetic_app, clientkey=self._synthetic_client))]
                return ClipReply(200, result)
            if self.unauthorized or not (self.authorized or application_key == self._synthetic_app):
                return ClipReply(401, dict(errors=[dict(description="synthetic authority refusal")], data=[]))
            if method == "GET":
                result = ClipReply(200, dict(errors=[], data=deepcopy(self.resources[path.rsplit("/", 1)[1]])))
            else:
                if self.timeout_before_write:
                    raise AdapterError("device-unreachable")
                identity = path.rsplit("/", 1)[1]
                allowed = {e.light: e.id for b in self.bindings for e in b.elements}
                if identity not in allowed or body.keys() - {"on", "dimming", "dynamics", "color", "color_temperature"}:
                    raise AdapterError("unsupported")
                reply = self.write_reply(identity) if callable(self.write_reply) else self.write_reply
                if reply is not None and not 200 <= reply.status < 300:
                    return reply
                self.commands.append(LightCommand(allowed[identity], deepcopy(body)))
                light = next(item for item in self.resources["light"] if item["id"] == identity)
                for key, fields in body.items():
                    light[key] = dict(light.get(key, {}), **deepcopy(fields))
                if self.timeout_after_write:
                    raise TimeoutError("synthetic uncertain write")
                result = reply or ClipReply(200, dict(errors=[], data=[dict(rid=identity, rtype="light")]))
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

    def reconciliation_fence(self, binding, *, dispatches):
        # This synchronous in-memory model applies every effective mutation
        # before returning/raising. It has no remote late-write queue. This is
        # ONLY fake evidence, never a firmware ordering attestation.
        return self.ordering_proven and self.inflight == 0

def make_hue(clock=None, listed_only=False, *, authorized=True, reviewed=True, store=None,
             is_current=lambda: True):
    clock = clock or ManualClock()
    fake = HueBridgeFake(clock, authorized=authorized)
    bridge = HueBridge(fake, clock=clock, wait=clock.advance, store=store or fake.store,
                       stream=fake if reviewed else None)
    adapter = HueAdapter(AdapterConfig("area", "hue", listed_only=listed_only), bridge=bridge,
                         binding=fake.binding, is_current=is_current)
    return adapter, fake, bridge


class HueTLSFake:
    """Real verified TLS + HTTP framing over an in-memory wire, no sockets.

    Keys stay in a private temporary directory and are never captured/printed.
    The configured address must be loopback. No network or production material.
    OpenSSL is required: verification tests must fail rather than skip silently.
    """

    bridge_id = "020000fffe000001"
    bridge_mac = "02:00:00:00:00:01"

    def __init__(self):
        self.payload = b'{"errors":[],"data":[]}'
        self.content_type = "application/json"
        self.chunked = False
        self.server_names = []

    def __enter__(self):
        self._directory = tempfile.TemporaryDirectory(prefix="hue-tls-fake-")
        root = Path(self._directory.name)
        (root / "ca.cnf").write_text(
            "[req]\nprompt=no\ndistinguished_name=dn\nx509_extensions=ca\n"
            "[dn]\nCN=Synthetic test CA\n[ca]\nbasicConstraints=critical,CA:TRUE\n"
            "keyUsage=critical,keyCertSign,cRLSign\nsubjectKeyIdentifier=hash\n")
        (root / "leaf.cnf").write_text(
            "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
            "extendedKeyUsage=serverAuth\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n")
        commands = [
            ["req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-pkeyopt", "ec_param_enc:named_curve",
             "-nodes", "-sha256", "-days", "1", "-config", "ca.cnf", "-keyout", "ca.key", "-out", "ca.pem"],
            ["req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-pkeyopt", "ec_param_enc:named_curve",
             "-nodes", "-subj", "/CN=" + self.bridge_id, "-keyout", "leaf.key", "-out", "leaf.csr"],
            ["x509", "-req", "-in", "leaf.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
             "-set_serial", "2", "-days", "1", "-sha256", "-extfile", "leaf.cnf", "-out", "leaf.pem"],
        ]
        for arguments in commands:
            result = subprocess.run(["openssl", *arguments], cwd=root, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=10)
            if result.returncode:
                self._directory.cleanup()
                raise AssertionError("synthetic TLS certificate generation failed")
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.context.load_verify_locations(cafile=str(root / "ca.pem"))
        server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_context.load_cert_chain(str(root / "leaf.pem"), str(root / "leaf.key"))
        server_context.set_servername_callback(lambda sock, name, ctx: self.server_names.append(name))
        self._server_context = server_context
        self.endpoint = "https://127.0.0.1:443"
        return self

    def attach(self, transport):
        """Exercise production connect()/request()/HTTPResponse through real TLS.

        Only TCP creation and SSL socket plumbing are substituted. The real SSL
        context verifies our generated CA/CN and negotiates actual TLS records.
        No authorization header or request body is retained in this fake.
        """
        create = transport._connection
        fake = self

        class Wire:
            def settimeout(self, value):
                pass
            def setsockopt(self, *args):
                pass
            def close(self):
                pass

        class TLSReader(io.RawIOBase):
            def __init__(self, client):
                self.client = client
            def readable(self):
                return True
            def readinto(self, target):
                data = self.client.read(len(target))
                target[:len(data)] = data
                return len(data)

        class TLSSocket(Wire):
            def __init__(self, context, server_hostname):
                self.c_in, self.c_out = ssl.MemoryBIO(), ssl.MemoryBIO()
                self.s_in, self.s_out = ssl.MemoryBIO(), ssl.MemoryBIO()
                self.client = context.wrap_bio(self.c_in, self.c_out, server_hostname=server_hostname)
                self.server = fake._server_context.wrap_bio(self.s_in, self.s_out, server_side=True)
                client_done = server_done = False
                for _ in range(16):
                    try:
                        if not client_done:
                            self.client.do_handshake()
                            client_done = True
                    except ssl.SSLWantReadError:
                        pass
                    self.transfer(self.c_out, self.s_in)
                    try:
                        if not server_done:
                            self.server.do_handshake()
                            server_done = True
                    except ssl.SSLWantReadError:
                        pass
                    self.transfer(self.s_out, self.c_in)
                    if client_done and server_done:
                        break
                else:
                    raise AssertionError("in-memory TLS handshake did not finish")

            @staticmethod
            def transfer(source, destination):
                while source.pending:
                    destination.write(source.read())

            def sendall(self, payload):
                self.client.write(payload)
                self.transfer(self.c_out, self.s_in)
                while True:
                    try:
                        if not self.server.read(65536):
                            break
                    except ssl.SSLWantReadError:
                        break

            def makefile(self, mode):
                header = b"HTTP/1.1 200 OK\r\nContent-Type: " + fake.content_type.encode() + b"\r\n"
                if fake.chunked:
                    header += b"Transfer-Encoding: chunked\r\n\r\n"
                    body = b""
                    for offset in range(0, len(fake.payload), 7):
                        chunk = fake.payload[offset:offset+7]
                        body += f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n"
                    body += b"0\r\n\r\n"
                else:
                    header += b"Content-Length: " + str(len(fake.payload)).encode() + b"\r\n\r\n"
                    body = fake.payload
                raw = header + body
                for offset in range(0, len(raw), 16384):
                    self.server.write(raw[offset:offset+16384])
                    self.transfer(self.s_out, self.c_in)
                try:
                    self.server.unwrap()  # close_notify, not an abrupt TLS EOF
                except ssl.SSLWantReadError:
                    pass
                self.transfer(self.s_out, self.c_in)
                return io.BufferedReader(TLSReader(self.client))

        class Context:
            def __init__(self, actual):
                self.actual = actual
            def wrap_socket(self, sock, *, server_hostname):
                return TLSSocket(self.actual, server_hostname)

        def connection(timeout):
            result = create(timeout)
            result._context = Context(result._context)
            def tcp(address, *args):
                if address != ("127.0.0.1", 443):
                    raise AssertionError("TLS fake accepts only loopback")
                return Wire()
            result._create_connection = tcp
            return result
        transport._connection = connection
        return transport

    def __exit__(self, *args):
        self._directory.cleanup()
