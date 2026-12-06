"""HueStream public-spec goldens and real DTLS-PSK, loopback only.

Protocol reference: https://developers.meethue.com/develop/hue-entertainment/hue-entertainment-api/
Public corroboration (pinned):
https://github.com/Apollon77/artnet-bridge/tree/e366fc671a43ae5eb6d5b1908c6fcba330bbd415/packages/protocol-hue
The independent literal vectors pin v2 offsets and RGB16 network byte order.
"""

from contextlib import contextmanager, redirect_stderr, redirect_stdout
import io
import shutil
import socket
import subprocess
import threading
import time
import unittest
from unittest.mock import patch

from service.adapters.base import AdapterError
from service.adapters.hue_dtls import OpenSSL, encode_frame, rgb16

AREA = "00000000-0000-0000-0000-000000000001"
IDENTITY = "00000000-0000-0000-0000-0000000002bc"
# Synthetic test authority, never loaded from production custody.
TEST_PSK = "0123456789abcdef" * 2


@contextmanager
def dtls_server(test):
    binary = shutil.which("openssl")
    if binary is None:
        test.skipTest("openssl binary absent: loopback DTLS-PSK server unavailable")
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    process = subprocess.Popen([binary, "s_server", "-dtls1_2", "-nocert", "-quiet",
        "-accept", f"127.0.0.1:{port}", "-psk", TEST_PSK, "-psk_identity", IDENTITY,
        "-cipher", "PSK-AES128-GCM-SHA256"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL)
    try:
        # Await the bound UDP listener, not a startup sleep masquerading as proof.
        deadline = time.monotonic() + 3
        while True:
            if process.poll() is not None:
                raise AssertionError("openssl loopback server failed to start")
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                try:
                    probe.bind(("127.0.0.1", port))
                except OSError:
                    break
            if time.monotonic() >= deadline:
                raise AssertionError("openssl loopback listener did not become ready")
            threading.Event().wait(.01)
        yield process, port
    finally:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)
        process.stdin.close()
        process.stdout.close()


def receive(test, process, expected):
    result = []
    done = threading.Event()
    def reader():
        result.append(process.stdout.read(len(expected)))
        done.set()
    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    test.assertTrue(done.wait(3), "DTLS server did not receive complete application frames")
    test.assertEqual(result, [expected])


class FrameTests(unittest.TestCase):
    def test_literal_v2_rgb_golden(self):
        golden = (b"HueStream\x02\x00\x7f\x00\x00\x00\x00"
                  b"00000000-0000-0000-0000-000000000001"
                  b"\x03\xff\xff\x00\x00\x00\x00"
                  b"\xc8\x12\x34\xab\xcd\x00\x01")
        self.assertEqual(encode_frame(AREA, 127, ((3, (65535, 0, 0)), (200, (0x1234, 0xabcd, 1)))), golden)
        self.assertEqual(len(golden), 66)
        self.assertEqual(golden[14], 0)  # RGB, not XY

    def test_sequence_and_boundary_channels(self):
        for seq in (0, 255):
            frame = encode_frame(AREA, seq, ((0, (0, 0, 0)), (255, (65535, 65535, 65535))))
            self.assertEqual(frame[:16], b"HueStream\x02\x00" + bytes((seq, 0, 0, 0, 0)))
            self.assertEqual(frame[52:], bytes.fromhex("00000000000000ffffffffffffff"))
        frame = encode_frame(AREA, 0, tuple((i, (0, 0, 0)) for i in range(20)))
        self.assertEqual(len(frame), 192)

    def test_closed_encoding_rejects_bad_inputs(self):
        for area, seq, channels in (("x" * 36, 0, ((0, (0, 0, 0)),)),
                (AREA, 256, ((0, (0, 0, 0)),)), (AREA, True, ((0, (0, 0, 0)),)),
                (AREA, 0, tuple((i, (0, 0, 0)) for i in range(21))), (AREA, 0, ()), (AREA, 0, ((256, (0, 0, 0)),)),
                (AREA, 0, ((0, (0, 0, 65536)),)), (AREA, 0, ((0, (0, 0, 0)), (0, (1, 1, 1))))):
            with self.assertRaises(AdapterError):
                encode_frame(area, seq, channels)

    def test_brightness_rgb_and_ct(self):
        self.assertEqual(rgb16(dict(hue=0, sat=100), 100), (65535, 0, 0))
        self.assertEqual(rgb16(dict(hue=120, sat=100), 50), (0, 32768, 0))
        self.assertEqual(rgb16(dict(hue=240, sat=0), 100), (65535, 65535, 65535))
        warm, cool = rgb16(dict(ct=500), 100), rgb16(dict(ct=153), 100)
        self.assertGreater(warm[0], warm[2])
        self.assertGreater(cool[2], warm[2])

    def test_library_failure_is_silent_and_unavailable(self):
        output = io.StringIO()
        from service.adapters.hue_dtls import _UNLOADED
        with patch.object(OpenSSL, "_loaded", _UNLOADED), patch.dict("os.environ", {"LIGHTYCON_LIBSSL": "/nonexistent/lightycon-libssl",
                                       "LIGHTYCON_LIBCRYPTO": "/nonexistent/lightycon-libcrypto"}), \
                redirect_stdout(output), redirect_stderr(output):
            self.assertIsNone(OpenSSL.load())
        self.assertEqual(output.getvalue(), "")


class LibrarySafety(unittest.TestCase):
    def test_load_memoizes_success_and_failure_for_the_process(self):
        import service.adapters.hue_dtls as dtls
        for failed in (False, True):
            with self.subTest(failed=failed), patch.object(OpenSSL, "_loaded", dtls._UNLOADED), \
                    patch.object(OpenSSL, "__init__", return_value=None, side_effect=ValueError() if failed else None) as init:
                first, second = OpenSSL.load(), OpenSSL.load()
                self.assertIs(first, second)
                self.assertEqual(init.call_count, 1)
                self.assertEqual(first is None, failed)

    def test_overrides_require_absolute_paths_before_dlopen(self):
        import service.adapters.hue_dtls as dtls
        for name in ("LIGHTYCON_LIBSSL", "LIGHTYCON_LIBCRYPTO"):
            with self.subTest(name=name), patch.object(OpenSSL, "_loaded", dtls._UNLOADED), \
                    patch.dict("os.environ", {name: "libssl.3.dylib"}), patch.object(dtls.C, "CDLL") as load:
                self.assertIsNone(OpenSSL.load())
                load.assert_not_called()

    def test_darwin_rejects_stubs_and_symlinks_before_dlopen(self):
        import service.adapters.hue_dtls as dtls
        for path in ("/usr/lib/libssl.dylib", "/tmp/synthetic-link"):
            with self.subTest(path=path), patch.object(OpenSSL, "_loaded", dtls._UNLOADED), \
                    patch.object(dtls.sys, "platform", "darwin"), \
                    patch.dict("os.environ", dict(LIGHTYCON_LIBSSL=path, LIGHTYCON_LIBCRYPTO=path)), \
                    patch.object(dtls.os.path, "realpath", return_value="/usr/lib/libssl.dylib") as realpath, \
                    patch.object(dtls.C, "CDLL") as load:
                self.assertIsNone(OpenSSL.load())
                realpath.assert_called()
                load.assert_not_called()

    def test_bare_override_does_not_abort_process(self):
        import sys
        code = ("import os; os.environ['LIGHTYCON_LIBSSL']='libssl.3.dylib'; "
                "os.environ['LIGHTYCON_LIBCRYPTO']='libcrypto.3.dylib'; "
                "from service.adapters.hue_dtls import OpenSSL; assert OpenSSL.load() is None")
        result = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.stderr, b"")

    def test_timeval_reads_native_usec_and_ignores_padding(self):
        import ctypes as C
        from types import SimpleNamespace
        import service.adapters.hue_dtls as dtls
        client = dtls.DTLSClient.__new__(dtls.DTLSClient)
        client._ssl, client._socket = 1, object()
        replies, delays = iter((0, 1)), []
        def ctrl(ssl, command, argument, pointer):
            if command == 73:
                timer = C.cast(pointer, C.POINTER(dtls.Timeval)).contents
                C.memset(pointer, 0xff, C.sizeof(timer))
                timer.tv_sec, timer.tv_usec = 0, 250000
                return 1
            return 0
        client._lib = SimpleNamespace(ERR_clear_error=lambda: None, SSL_get_error=lambda *args: 2, SSL_ctrl=ctrl)
        with patch.object(dtls.select, "select", side_effect=lambda r, w, e, delay: delays.append(delay)):
            client._run(lambda ssl: next(replies), time.monotonic() + 1, handshake=True)
        self.assertEqual(delays, [.25])
        self.assertIs(dtls.Timeval._fields_[1][1], C.c_int32 if dtls.sys.platform == "darwin" else C.c_long)

    def test_release_close_notify_is_once_and_frees_after_shutdown_failure(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from service.adapters.hue_dtls import DTLSClient
        client = DTLSClient.__new__(DTLSClient)
        client._lock, client._ssl, client._ctx = threading.RLock(), 1, 2
        client._socket, client._callback = Mock(), object()
        sock = client._socket
        client._lib = SimpleNamespace(ERR_clear_error=Mock(),
            SSL_shutdown=Mock(side_effect=OSError()), SSL_free=Mock(), SSL_CTX_free=Mock())
        client.close()
        client.close()
        client._lib.SSL_shutdown.assert_called_once_with(1)
        client._lib.SSL_free.assert_called_once_with(1)
        client._lib.SSL_CTX_free.assert_called_once_with(2)
        sock.close.assert_called_once()
        self.assertIsNone(client._callback)

    def test_write_refuses_above_192_bytes_before_calling_openssl(self):
        import service.adapters.hue_dtls as dtls
        client = dtls.DTLSClient.__new__(dtls.DTLSClient)
        client._lock, client._ssl = threading.RLock(), 1
        with self.assertRaises(AdapterError):
            client.write(b"x" * 193, timeout=1)



class LoopbackDTLS(unittest.TestCase):
    def setUp(self):
        self.library = OpenSSL.load()
        if self.library is None:
            self.skipTest("OpenSSL 3 shared libraries unavailable; set LIGHTYCON_LIBSSL and LIGHTYCON_LIBCRYPTO")

    def test_handshake_and_multiple_real_frames(self):
        with dtls_server(self) as (process, port):
            client = self.library.connect("127.0.0.1", port, IDENTITY, TEST_PSK, timeout=1)
            try:
                first = encode_frame(AREA, 255, ((11, (65535, 0, 32768)),))
                second = encode_frame(AREA, 0, ((3, (0, 65535, 0)),))
                client.write(first, timeout=1)
                client.write(second, timeout=1)
                maximum = encode_frame(AREA, 1, tuple((i, (0, 0, 65535)) for i in range(20)))
                client.write(maximum, timeout=1)
                receive(self, process, first + second + maximum)
            finally:
                client.close()
                client.close()
            with self.assertRaises(AdapterError):
                client.write(first, timeout=1)

    def test_wrong_psk_fails_with_fixed_private_error(self):
        with dtls_server(self) as (_, port):
            output = io.StringIO()
            with redirect_stdout(output), redirect_stderr(output):
                with self.assertRaises(AdapterError) as error:
                    self.library.connect("127.0.0.1", port, IDENTITY, "fe" * 16, timeout=.25)
            self.assertEqual(str(error.exception), "device-unreachable")
            self.assertEqual(output.getvalue(), "")
            self.assertIsNone(error.exception.__cause__)
            self.assertIsNone(error.exception.__context__)
            trace = error.exception.__traceback__
            while trace:
                if trace.tb_frame.f_code.co_filename.endswith("hue_dtls.py"):
                    values = trace.tb_frame.f_locals
                    self.assertTrue(all(values.get(name) is None for name in ("psk", "client_key", "callback")))
                trace = trace.tb_next

    def test_no_server_has_bounded_handshake(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as occupied:
            occupied.bind(("127.0.0.1", 0))
            with self.assertRaises(AdapterError):
                self.library.connect("127.0.0.1", occupied.getsockname()[1], IDENTITY, TEST_PSK, timeout=.05)


if __name__ == "__main__":
    unittest.main()
