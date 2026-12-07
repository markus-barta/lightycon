"""Private direct HTTP and durable recovery storage for the WLED adapter.

No discovery, proxy, redirects, retries, connection pooling or credentials.
Only numeric configured addresses are accepted; the default is loopback.
Construction opens no socket. RecoveryJournal is explicit private storage I/O.
"""

from copy import deepcopy
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
import threading
import time

from .base import AdapterError, MAX_RAW_BYTES, canonical_bytes, check_private_json_depth
from .wled import (
    WledMissingMap, WledNotSent, WledPending, WledThrottle, WledTransport,
    _decode, validate_state,
)


class RecoveryJournal:
    """One controller/output journal; writes use fsync/replace/directory-fsync.

    The private directory must already exist, owned by this user with mode
    0700. A held advisory lock excludes a second owner. No raw pixel payload,
    endpoint or response is stored. Invalid/missing existing state fails closed
    in the adapter; a new journal requires explicit commissioning opt-in.
    Only the main path is committed. A safe owned .next file is uncommitted
    scratch, ignored at startup and overwritten on the next save under flock.
    """

    def __init__(self, path, *, create=False):
        self.path = Path(path)
        self._mutex = threading.Lock()
        self._save_gate = threading.Lock()
        parent = self.path.parent.lstat()
        if (not self.path.is_absolute() or not stat.S_ISDIR(parent.st_mode)
                or parent.st_uid != os.getuid() or stat.S_IMODE(parent.st_mode) != 0o700
                or self.path.parent.resolve() != self.path.parent):
            raise AdapterError("unsupported")
        self._lock_fd = self._open(self.path.with_name(self.path.name + ".lock"), create=True)
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._value = self._read()
            if self._value is None and not create:
                raise AdapterError("ambiguous-command")
        except Exception:
            os.close(self._lock_fd)
            self._lock_fd = None
            raise AdapterError("ambiguous-command") from None

    @staticmethod
    def _open(path, *, create=False):
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | (os.O_CREAT if create else 0), 0o600)
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            os.close(fd)
            raise AdapterError("unsupported")
        return fd

    def _read(self):
        try:
            fd = self._open(self.path)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as stream:
            raw = stream.read(131073)
        if len(raw) > 131072:
            raise AdapterError("ambiguous-command")
        def pairs(items):
            value = {}
            for key, item in items:
                if key in value:
                    raise ValueError()
                value[key] = item
            return value
        check_private_json_depth(raw)
        return json.loads(raw, object_pairs_hook=pairs)

    def load(self):
        with self._mutex:
            return deepcopy(self._value)

    def save(self, value, *, deadline=None, mono=time.monotonic):
        acquired = (self._save_gate.acquire() if deadline is None else
                    self._save_gate.acquire(timeout=max(0, deadline-mono())))
        if not acquired:
            raise AdapterError("ambiguous-command")
        if deadline is None:
            try:
                return self._save(value)
            finally:
                self._save_gate.release()
        done, errors = threading.Event(), []
        def persist():
            try:
                self._save(value)
            except Exception:
                errors.append(True)
            finally:
                self._save_gate.release()
                done.set()
        try:
            threading.Thread(target=persist, daemon=True).start()
        except Exception:
            self._save_gate.release()
            raise AdapterError("ambiguous-command") from None
        if not done.wait(max(0, deadline-mono())) or errors or mono() >= deadline:
            # At most one durable write remains in flight. Its possible late
            # mark is conservative. A later save must wait for this worker and
            # durably supersede it before another transmission is authorized.
            raise AdapterError("ambiguous-command")

    def _save(self, value):
        raw = canonical_bytes(value)
        if len(raw) > 131072 or self._lock_fd is None:
            raise AdapterError("ambiguous-command")
        with self._mutex:
            # replace is the commit point. A crash before it leaves only an
            # uncommitted scratch file. Reuse it after the same ownership,
            # no-follow, mode and link checks as the main journal; never touch
            # an unexpected file or weaken the committed record.
            temporary = self.path.with_name(self.path.name + ".next")
            fd = self._open(temporary, create=True)
            with os.fdopen(fd, "wb") as stream:
                stream.truncate(0)
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            self._value = deepcopy(value)

    def close(self):
        with self._mutex:
            if self._lock_fd is not None:
                os.close(self._lock_fd)
                self._lock_fd = None


class _HttpAttempt:
    """One bounded background request; no wrapper can retain the descriptor."""

    def __init__(self, binding, method, path, body, deadline, is_current):
        self.binding, self.method, self.path = binding, method, path
        self.body, self.deadline, self.is_current = body, deadline, is_current
        self._mutex = threading.RLock()
        self._done = threading.Event()
        self._socket = None
        self._callbacks = []
        self._value = self._error = None
        self.closed_at = None
        self.closure_verified = False
        self.linger_verified = False
        self.reply_validated = False
        self.abort_fallback_close = False
        self._aborted = False
        self._read_shutdown = False
        # D starts at the caller's deadline, never at the socket timeout.
        self.drain_until = deadline + 30 if method == "POST" else deadline
        self._timer = threading.Timer(max(0, self.drain_until-binding.mono()), self.abort)
        self._timer.daemon = True
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._timer.start()
        try:
            self._thread.start()
        except Exception:
            self._timer.cancel()
            raise

    def _shutdown_read(self):
        # Called under the mutex; keep the fd valid for a recv not yet entered.
        if self._socket is not None and not self._read_shutdown:
            self._read_shutdown = True
            try:
                self._socket.shutdown(socket.SHUT_RD)
            except OSError:
                # Unconnected/already shut-down sockets still need close.
                pass

    def _close(self):
        with self._mutex:
            if self._socket is not None:
                sock = self._socket
                abortive = True
                if self.reply_validated and not self._aborted:
                    try:
                        # The complete reply was read and validated. Change
                        # linger only here, under the same mutex as abort.
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 0, 0))
                        abortive = False
                    except OSError:
                        pass  # Keep the verified reset policy if disabling fails.
                if abortive:
                    self._shutdown_read()  # SHUT_RD sends no FIN before the RST.
                sock.close()
                self.closure_verified = abortive and self.linger_verified and sock.fileno() == -1
                self.closed_at = self.binding.mono()
                self._socket = None

    def abort(self):
        with self._mutex:
            if self._done.is_set():
                return
            self._aborted = True
            self._error = TimeoutError()
            self._shutdown_read()
        if threading.current_thread() is self._thread:
            # A request-thread abort must never wait for its own finally.
            self._close()
            self._finish()
        elif not self._done.wait(1):
            # Never wait under the mutex: the request thread needs it to close.
            # A stuck connect/send still gets a bounded, evidenced fallback.
            with self._mutex:
                if self._done.is_set():
                    return
                if self._socket is not None:
                    self.abort_fallback_close = True
                self._close()
            self._finish()

    def _finish(self):
        with self._mutex:
            if self._done.is_set():
                return
            self._done.set()
            callbacks, self._callbacks = self._callbacks, []
        for callback in callbacks:
            callback(self)

    def add_done_callback(self, callback):
        with self._mutex:
            if not self._done.is_set():
                self._callbacks.append(callback)
                return
        callback(self)

    def wait(self, deadline):
        if not self._done.wait(max(0, deadline-self.binding.mono())):
            raise WledPending(self)
        return self.result()

    def result(self):
        if not self._done.is_set():
            raise WledPending(self)
        if self._error is not None:
            raise self._error
        return self._value

    def _run(self):
        sent = False
        try:
            family = socket.AF_INET6 if self.binding.address.version == 6 else socket.AF_INET
            sock = socket.socket(family, socket.SOCK_STREAM)
            with self._mutex:
                if self._aborted:
                    sock.close()
                    return
                self._socket = sock
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                self.linger_verified = struct.unpack("ii", sock.getsockopt(socket.SOL_SOCKET, socket.SO_LINGER, 8)) == (1, 0)
                if not self.linger_verified:
                    raise WledNotSent()
            sock.settimeout(max(.001, self.deadline-self.binding.mono()))
            sock.connect((str(self.binding.address), self.binding.port))
            if not self.is_current() or self.binding.mono() >= self.deadline:
                raise WledNotSent()
            encoded = b"" if self.body is None else canonical_bytes(self.body)
            # No caller headers, proxy path, redirect or retry logic exists.
            host = f"[{self.binding.address}]" if family == socket.AF_INET6 else str(self.binding.address)
            headers = (f"{self.method} {self.path} HTTP/1.1\r\nHost: {host}\r\n"
                       f"Connection: close\r\nContent-Type: application/json\r\nContent-Length: {len(encoded)}\r\n\r\n").encode("ascii")
            sent = True  # partial send failure can already have an effect.
            sock.sendall(headers + encoded)
            sock.settimeout(max(.001, self.drain_until-self.binding.mono()))
            value = self._response(sock)
            with self._mutex:
                if not self._aborted:
                    self._value = value
        except Exception as error:
            with self._mutex:
                if not self._aborted:
                    self._error = error if sent else WledNotSent()
        finally:
            self._close()
            self._timer.cancel()
            self._finish()

    def _response(self, sock):
        data = bytearray()
        while b"\r\n\r\n" not in data:
            chunk = sock.recv(4096)
            if not chunk or len(data) + len(chunk) > 16384:
                raise ValueError()
            data.extend(chunk)
        head, body = bytes(data).split(b"\r\n\r\n", 1)
        lines = head.decode("ascii").split("\r\n")
        version, code, _ = lines[0].split(" ", 2)
        if version not in ("HTTP/1.0", "HTTP/1.1") or len(code) != 3 or not code.isdigit():
            raise ValueError()
        headers = {}
        for line in lines[1:]:
            key, value = line.split(":", 1)
            key = key.strip().lower()
            if key in headers:
                raise ValueError()
            headers[key] = value.strip()
        status = int(code)
        # 0.15.3 serves its gzip HTML 404 page for an absent map. The status
        # establishes absence; no JSON or content decoding is needed. Still
        # validate framing and read the complete body before a graceful close.
        missing_map = (status == 404 and self.method == "GET"
                       and re.fullmatch(r"/ledmap(?:[1-9][0-9]{0,2})?\.json", self.path))
        length = headers.get("content-length", "")
        if (not length.isascii() or not length.isdecimal() or int(length) > MAX_RAW_BYTES
                or "transfer-encoding" in headers
                or not missing_map and headers.get("content-encoding", "identity") != "identity"):
            raise ValueError()
        length = int(length)
        while len(body) < length:
            chunk = sock.recv(min(65536, length-len(body)))
            if not chunk:
                raise ValueError()
            body += chunk
        if len(body) != length:
            raise ValueError()
        if missing_map:
            self.reply_validated = True
            raise WledMissingMap()
        if status == 429:
            retry = headers.get("retry-after", "")
            raise WledThrottle(float(retry) if retry.isascii() and retry.isdecimal() else None)
        if status == 503 and self.method == "GET" and body == b'{"error":3}':
            self.reply_validated = True
            retry = headers.get("retry-after", "")
            raise WledThrottle(float(retry) if retry.isascii() and retry.isdecimal() else None)
        if status not in (200, 400, 503):
            raise ValueError()
        if status != 200 and body not in (b'{"error":3}', b'{"error":9}'):
            raise ValueError()
        decoded = _decode(body)
        self.reply_validated = self.method == "GET" or WledTransport._write_outcome(decoded) != "uncertain"
        return body


class WledHttpBinding:
    """Reviewed direct WLED 0.15.3 HTTP profile; never follows redirects.

    An adapter using this binding requires a durable RecoveryJournal. Injected
    socket-free callables remain available for protocol tests; those do not
    qualify for automatic availability relaxation.
    """
    recovery_profile = "wled-0-15-3-direct-v1"

    def __init__(self, address="127.0.0.1", port=80, *, mono=time.monotonic):
        try:
            self.address = ipaddress.ip_address(address)
        except ValueError:
            raise AdapterError("bad-request") from None
        if type(port) is not int or not 1 <= port <= 65535:
            raise AdapterError("bad-request")
        self.port, self.mono = port, mono
        self.last_attempt = None

    def __call__(self, method, path, body=None, *, deadline, is_current):
        read = method == "GET" and body is None and (path in ("/json/info", "/json/state", "/json/si", "/json/eff")
            or re.fullmatch(r"/ledmap(?:[1-9][0-9]{0,2})?\.json", path))
        write = method == "POST" and path == "/json/state"
        if not (read or write):
            raise WledNotSent()
        if write and len(canonical_bytes(body)) >= 16384:
            raise WledNotSent()
        if write:
            try:
                ids = tuple(s["id"] for s in body["seg"])
                validate_state(body, ids, tuple(s["id"] for s in body["seg"] if s.get("frz") is False))
            except Exception:
                raise WledNotSent() from None
        self.last_attempt = None
        try:
            self.last_attempt = _HttpAttempt(self, method, path, body, deadline, is_current)
        except Exception:
            raise WledNotSent() from None
        return self.last_attempt.wait(deadline)
