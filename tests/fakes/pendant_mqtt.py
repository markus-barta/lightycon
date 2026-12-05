"""Loopback-only MQTT v5 broker, reused from the pendant gate's QoS-0 probe.

No installed broker, real lamp, deployment authority or non-loopback listener.
"""
import socket
import struct
import threading
import time


def _varint(n):
    out = bytearray()
    while True:
        b = n % 128
        n //= 128
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _read_exact(conn, n):
    data = b""
    while len(data) < n:
        chunk = conn.recv(n - len(data))
        if not chunk:
            raise EOFError()
        data += chunk
    return data


def _read_varint(conn):
    mult, value = 1, 0
    while True:
        b = _read_exact(conn, 1)[0]
        value += (b & 0x7F) * mult
        if not b & 0x80:
            return value
        mult *= 128


def _parse_varint(buf, pos):
    mult, value = 1, 0
    while True:
        b = buf[pos]
        pos += 1
        value += (b & 0x7F) * mult
        if not b & 0x80:
            return value, pos
        mult *= 128


class Broker:
    def __init__(self):
        self.listener = socket.socket()
        try:
            self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.listener.bind(("127.0.0.1", 0))
            self.listener.listen(8)
        except Exception:
            self.listener.close()
            raise
        self.listener.settimeout(.1)
        self.port = self.listener.getsockname()[1]
        self.publishes = []          # (time, topic, payload)
        self.connects = 0
        self.subscribes = []
        self.conn = None
        self.connections = []
        self.closed = threading.Event()
        self.disconnected = threading.Event()
        self.stall = False           # stop reading after SUBACK
        self.answer_get = True       # z2m-like: answer /get with a full nonretained state report
        self.report = b'{"state":"OFF","brightness":200,"color_mode":"hs","color":{"hue":30,"saturation":100}}'
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self._accept, daemon=True)
        self.thread.start()

    def _accept(self):
        while not self.closed.is_set():
            try:
                conn, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with self.lock:
                self.conn = conn
                self.connections.append(conn)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        try:
            while not self.closed.is_set():
                if self.stall and self.subscribes:
                    time.sleep(.05)
                    continue
                first = _read_exact(conn, 1)[0]
                length = _read_varint(conn)
                body = _read_exact(conn, length) if length else b""
                kind = first & 0xF0
                if kind == 0x10:
                    self.connects += 1
                    conn.sendall(b"\x20\x03\x00\x00\x00")
                elif kind == 0x80:
                    pid = body[:2]
                    plen, pos = _parse_varint(body, 2)
                    pos += plen
                    filters = []
                    while pos < len(body):
                        n = struct.unpack(">H", body[pos:pos + 2])[0]
                        filters.append((body[pos + 2:pos + 2 + n].decode(), body[pos + 2 + n]))
                        pos += 3 + n
                    self.subscribes.append(filters)
                    payload = pid + b"\x00" + bytes(len(filters))
                    conn.sendall(b"\x90" + _varint(len(payload)) + payload)
                elif kind == 0x30:
                    n = struct.unpack(">H", body[:2])[0]
                    topic = body[2:2 + n].decode()
                    plen, pos = _parse_varint(body, 2 + n)
                    self.publishes.append((time.monotonic(), topic, bytes(body[pos + plen:])))
                    if topic.endswith("/get") and self.answer_get:
                        threading.Thread(target=self._answer, args=(topic[:-4],), daemon=True).start()
                elif kind == 0xC0:
                    conn.sendall(b"\xd0\x00")
                elif kind == 0xE0:
                    self.disconnected.set()
                    conn.close()
                    return
        except (EOFError, OSError):
            try:
                conn.close()
            except OSError:
                pass

    def send(self, topic, payload, retain=False):
        t = topic.encode()
        body = struct.pack(">H", len(t)) + t + b"\x00" + payload
        with self.lock:
            self.conn.sendall(bytes([0x30 | (1 if retain else 0)]) + _varint(len(body)) + body)

    def _answer(self, base):
        time.sleep(.05)
        try:
            self.send(base, self.report)
        except (OSError, AttributeError):
            pass

    def drop(self):
        with self.lock:
            conn, self.conn = self.conn, None
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        conn.shutdown(socket.SHUT_RDWR)
        conn.close()

    def close(self):
        self.closed.set()
        self.listener.close()
        with self.lock:
            connections = list(self.connections)
        for conn in connections:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()
        self.thread.join(1)
