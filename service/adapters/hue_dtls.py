"""Private, client-only OpenSSL 3 DTLS 1.2 PSK transport for HueStream v2.

No discovery, logging, key export, raw record capture or automatic frame replay.
OpenSSL owns the protocol/crypto; this module owns the socket and C lifetimes.
"""

import colorsys
import ctypes as C
from ctypes.util import find_library
import ipaddress
import math
import os
import re
import select
import socket
import struct
import sys
import threading
import time

from .base import AdapterError

CIPHER = b"PSK-AES128-GCM-SHA256"
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_PSK_CALLBACK = C.CFUNCTYPE(C.c_uint, C.c_void_p, C.c_char_p, C.c_void_p,
                           C.c_uint, C.c_void_p, C.c_uint)
_UNLOADED = object()


class Timeval(C.Structure):
    _fields_ = [("tv_sec", C.c_long),
                ("tv_usec", C.c_int32 if sys.platform == "darwin" else C.c_long)]


def encode_frame(area, sequence, channels):
    """Hue Entertainment v2: RGB16 network order, native one-byte channel IDs.

    Layout pinned by public protocol goldens in test_hue_dtls.py. channels is
    an explicit sequence of (id, (r,g,b)), each component an unsigned 16-bit int.
    """
    if (not isinstance(area, str) or not _UUID.fullmatch(area)
            or type(sequence) is not int or not 0 <= sequence <= 255
            or not isinstance(channels, (tuple, list)) or not 1 <= len(channels) <= 20):
        raise AdapterError("bad-request")
    frame = bytearray(b"HueStream\x02\x00" + bytes((sequence, 0, 0, 0, 0)) + area.encode("ascii"))
    seen = set()
    for item in channels:
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            raise AdapterError("bad-request")
        channel, rgb = item
        if (type(channel) is not int or not 0 <= channel <= 255 or channel in seen
                or not isinstance(rgb, (tuple, list)) or len(rgb) != 3
                or any(type(v) is not int or not 0 <= v <= 65535 for v in rgb)):
            raise AdapterError("bad-request")
        seen.add(channel)
        frame.extend(struct.pack("!BHHH", channel, *rgb))
    return bytes(frame)


def rgb16(colour, brightness):
    """HS or CT scene sample to sRGB, with brightness in the frame exactly once."""
    if type(brightness) is not int or not 1 <= brightness <= 100:
        raise AdapterError("bad-request")
    from .hue import _colour, _xy
    if not _colour(colour):
        raise AdapterError("bad-request")
    if "hue" in colour:
        rgb = colorsys.hsv_to_rgb(colour["hue"] / 360, colour["sat"] / 100, 1)
    else:
        xy = _xy(colour)
        x, y = xy["x"], xy["y"]
        xyz = (x / y, 1, (1 - x - y) / y)
        linear = [max(0, sum(a * b for a, b in zip(row, xyz))) for row in (
            (3.2404542, -1.5371385, -.4985314),
            (-.9692660, 1.8760108, .0415560),
            (.0556434, -.2040259, 1.0572252))]
        scale = max(1, *linear)
        rgb = [12.92 * (v / scale) if v / scale <= .0031308
               else 1.055 * (v / scale) ** (1 / 2.4) - .055 for v in linear]
    return tuple(round(min(1, max(0, v)) * brightness / 100 * 65535) for v in rgb)


class OpenSSL:
    """Narrow typed ABI; load failure is an unavailable capability, never a log."""

    _loaded = _UNLOADED
    _load_lock = threading.Lock()

    @classmethod
    def load(cls):
        with cls._load_lock:
            if cls._loaded is _UNLOADED:
                try:
                    cls._loaded = cls()
                except Exception:
                    cls._loaded = None
            return cls._loaded

    def __init__(self):
        def path_for(name):
            override = os.environ.get("LIGHTYCON_LIB" + name.upper())
            if override is not None and not os.path.isabs(override):
                raise ValueError()
            path = override if override is not None else find_library(name)
            if not path or sys.platform == "darwin" and not os.path.isabs(path):
                raise ValueError()
            path = os.path.realpath(path) if os.path.isabs(path) else path
            # macOS compatibility stubs abort on use, including via symlinks.
            if sys.platform == "darwin" and (path == "/usr/lib" or path.startswith("/usr/lib/")):
                raise ValueError()
            return path
        crypto_path, ssl_path = path_for("crypto"), path_for("ssl")
        self.crypto, self.ssl = C.CDLL(crypto_path), C.CDLL(ssl_path)
        if C.cast(self.crypto.BIO_new_dgram, C.c_void_p).value != C.cast(self.ssl.BIO_new_dgram, C.c_void_p).value:
            raise ValueError()  # libssl and the override must use the SAME libcrypto
        def bind(lib, name, result, *args):
            fn = getattr(lib, name)
            fn.restype, fn.argtypes = result, list(args)
            setattr(self, name, fn)
        p, i, l = C.c_void_p, C.c_int, C.c_long
        bind(self.crypto, "OpenSSL_version_num", C.c_ulong)
        # Check both handles, so an accidental LibreSSL/other-major override
        # cannot be used with OpenSSL's opaque pointers or numeric controls.
        bind(self.ssl, "OpenSSL_version_num", C.c_ulong)
        if self.crypto.OpenSSL_version_num() >> 28 != 3 or self.OpenSSL_version_num() >> 28 != 3:
            raise ValueError()
        for name, result, args in (
                ("DTLS_client_method", p, ()), ("SSL_CTX_new", p, (p,)),
                ("SSL_CTX_free", None, (p,)), ("SSL_CTX_ctrl", l, (p, i, l, p)),
                ("SSL_CTX_set_cipher_list", i, (p, C.c_char_p)),
                ("SSL_CTX_set_psk_client_callback", None, (p, _PSK_CALLBACK)),
                ("SSL_new", p, (p,)), ("SSL_free", None, (p,)),
                ("SSL_set_bio", None, (p, p, p)), ("SSL_ctrl", l, (p, i, l, p)),
                ("SSL_connect", i, (p,)), ("SSL_get_error", i, (p, i)),
                ("SSL_write", i, (p, p, i)), ("SSL_shutdown", i, (p,)),
                ("SSL_get_version", C.c_char_p, (p,)),
                ("SSL_get_current_cipher", p, (p,)),
                ("SSL_CIPHER_get_name", C.c_char_p, (p,))):
            bind(self.ssl, name, result, *args)
        bind(self.crypto, "BIO_new_dgram", p, i, i)
        bind(self.crypto, "BIO_ctrl", l, p, i, l, p)
        bind(self.crypto, "BIO_free", i, p)
        bind(self.crypto, "ERR_clear_error", None)

    def connect(self, host, port, identity, client_key, *, timeout):
        try:
            return DTLSClient(self, host, port, identity, client_key, timeout=timeout)
        finally:
            del client_key


class DTLSClient:
    """One connected nonblocking UDP socket. All C calls serialize with close."""

    def __init__(self, library, host, port, identity, client_key, *, timeout):
        self._lib, self._ctx, self._ssl, self._socket, self._callback = library, None, None, None, None
        self._lock = threading.RLock()
        try:
            address = ipaddress.ip_address(host)  # numeric only, no DNS wait
            if (address.version != 4 or type(port) is not int or not 1 <= port <= 65535
                    or not isinstance(identity, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", identity)
                    or not isinstance(client_key, str) or not re.fullmatch(r"[0-9a-fA-F]{32}", client_key)):
                raise ValueError()
            deadline = self._deadline(timeout)
            app, psk = identity.encode("ascii") + b"\0", bytes.fromhex(client_key)
            @_PSK_CALLBACK
            def callback(_ssl, _hint, identity_ptr, identity_max, psk_ptr, psk_max):
                # No Python exception may cross the C callback boundary.
                try:
                    if len(app) > identity_max or len(psk) > psk_max:
                        return 0
                    C.memmove(identity_ptr, app, len(app))
                    C.memmove(psk_ptr, psk, len(psk))
                    return len(psk)
                except Exception:
                    return 0
            self._callback = callback  # strong reference through SSL_free
            lib = self._lib
            self._ctx = lib.SSL_CTX_new(lib.DTLS_client_method())
            if not self._ctx:
                raise ValueError()
            # ssl.h macro controls: exact DTLS1_2_VERSION, min and max.
            if (lib.SSL_CTX_ctrl(self._ctx, 123, 0xFEFD, None) != 1
                    or lib.SSL_CTX_ctrl(self._ctx, 124, 0xFEFD, None) != 1
                    or lib.SSL_CTX_set_cipher_list(self._ctx, CIPHER) != 1):
                raise ValueError()
            lib.SSL_CTX_set_psk_client_callback(self._ctx, callback)
            self._ssl = lib.SSL_new(self._ctx)
            if not self._ssl:
                raise ValueError()
            self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._socket.setblocking(False)
            self._socket.connect((str(address), port))
            bio = lib.BIO_new_dgram(self._socket.fileno(), 0)  # BIO_NOCLOSE: Python owns fd
            if not bio:
                raise ValueError()
            # BIO_CTRL_DGRAM_SET_CONNECTED. sockaddr_in differs on BSD/macOS.
            family = bytes((16, socket.AF_INET)) if sys.platform == "darwin" else struct.pack("@H", socket.AF_INET)
            peer = C.create_string_buffer(family + struct.pack("!H", port) + address.packed + b"\0" * 8)
            if lib.BIO_ctrl(bio, 32, 0, peer) != 1:
                lib.BIO_free(bio)
                raise ValueError()
            lib.SSL_set_bio(self._ssl, bio, bio)  # one BIO, ownership transferred once
            self._run(lib.SSL_connect, deadline, handshake=True)
            if (lib.SSL_get_version(self._ssl) != b"DTLSv1.2"
                    or lib.SSL_CIPHER_get_name(lib.SSL_get_current_cipher(self._ssl)) != CIPHER):
                raise ValueError()
        except Exception:
            try:
                self.close()
            except Exception:
                pass
        else:
            return
        # Raise outside the handler: suppressed context still retains its
        # traceback and PSK callback closure. Clear our traceback locals too.
        client_key = psk = app = callback = None
        raise AdapterError("device-unreachable") from None

    @staticmethod
    def _deadline(timeout):
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 3:
            raise AdapterError("deadline-exceeded")
        return time.monotonic() + timeout

    def _run(self, fn, deadline, *args, handshake=False):
        lib = self._lib
        while True:
            if time.monotonic() >= deadline:
                raise AdapterError("device-unreachable")
            lib.ERR_clear_error()  # SSL_get_error needs this thread's queue clear
            result = fn(self._ssl, *args)
            if result > 0:
                return result
            error = lib.SSL_get_error(self._ssl, result)
            if error not in (2, 3):  # SSL_ERROR_WANT_READ / WANT_WRITE
                raise AdapterError("device-unreachable")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AdapterError("device-unreachable")
            timer = Timeval()
            delay = remaining
            if handshake and lib.SSL_ctrl(self._ssl, 73, 0, C.byref(timer)) == 1:
                delay = min(delay, max(0, timer.tv_sec + timer.tv_usec / 1000000))
            select.select([self._socket] if error == 2 else [],
                          [self._socket] if error == 3 else [], [], delay)
            if time.monotonic() >= deadline:
                raise AdapterError("device-unreachable")
            if handshake and lib.SSL_ctrl(self._ssl, 74, 0, None) < 0:  # HANDLE_TIMEOUT
                raise AdapterError("device-unreachable")

    def write(self, frame, *, timeout):
        with self._lock:
            if self._ssl is None or not isinstance(frame, bytes) or not 1 <= len(frame) <= 192:
                raise AdapterError("device-unreachable")
            buffer = C.create_string_buffer(frame)
            try:
                if self._run(self._lib.SSL_write, self._deadline(timeout), buffer, len(frame)) != len(frame):
                    raise ValueError()
            except Exception:
                self.close()
                raise AdapterError("device-unreachable") from None

    def close(self):
        with self._lock:
            ssl, ctx, sock = self._ssl, self._ctx, self._socket
            self._ssl = self._ctx = self._socket = None
            try:
                if ssl:
                    # One best-effort nonblocking close_notify, no peer wait.
                    try:
                        self._lib.ERR_clear_error()
                        self._lib.SSL_shutdown(ssl)
                    except Exception:
                        pass
                    finally:
                        self._lib.SSL_free(ssl)
            finally:
                try:
                    if ctx:
                        self._lib.SSL_CTX_free(ctx)
                finally:
                    try:
                        if sock:
                            sock.close()
                    finally:
                        self._callback = None
