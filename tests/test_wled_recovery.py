"""Deterministic recovery lifecycle and private direct transport boundaries."""

from copy import deepcopy
from dataclasses import replace
import json
import os
from pathlib import Path
import socket
import struct
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from service.adapters.base import AdapterConfig, AdapterError, ColourFrame, PlaySettings, Sample
from service.adapters.memory import ManualClock
from service.adapters.wled import WledAdapter, WledPending, WledTransport
from service.adapters.wled_io import RecoveryJournal, WledHttpBinding, _HttpAttempt
from fakes.wled_fake import WledFake
from test_adapter_interface import ErrorAssertions


class ControlledAttempt:
    def __init__(self, clock, deadline):
        self.clock, self.drain_until = clock, deadline + 30
        self.closure_verified = False
        self.closed_at = None
        self.callbacks = []
        self.done = False
        self.value = None
        self.error = None
        self.aborts = 0

    def add_done_callback(self, callback):
        if self.done:
            callback(self)
        else:
            self.callbacks.append(callback)

    def result(self):
        if self.error:
            raise self.error
        return self.value

    def reply(self, value):
        self.value = value
        self.closed_at, self.closure_verified = self.clock().mono, True
        self.done = True
        callbacks, self.callbacks = self.callbacks, []
        for callback in callbacks:
            callback(self)

    def abort(self):
        self.aborts += 1
        self.error = TimeoutError()
        self.reply(None)


class ControlledBinding(WledHttpBinding):
    """Explicit fake of the reviewed profile; no socket can be opened."""
    def __init__(self, fake):
        super().__init__(mono=lambda: fake.clock().mono)
        self.fake = fake
        self.pending = False
        self.crash = False

    def __call__(self, method, path, body=None, *, deadline, is_current):
        if method == "POST" and self.crash:
            raise SystemExit()  # after durable mark, before timeout accounting
        value = self.fake.request(method, path, body, deadline=deadline, is_current=is_current)
        if method == "POST" and self.pending:
            self.last_attempt = ControlledAttempt(self.fake.clock, deadline)
            self.fake.clock.advance(max(0, deadline-self.fake.clock().mono))
            raise WledPending(self.last_attempt)
        return value


class RecoveryTests(ErrorAssertions, unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        os.chmod(self.directory.name, 0o700)
        self.path = Path(self.directory.name).resolve() / "recovery.json"
        self.journal = RecoveryJournal(self.path, create=True)
        self.fake = WledFake()
        self.binding = ControlledBinding(self.fake)
        self.adapter = self.make_adapter()
        self.adapter._save_recovery()  # explicit fixture commissioning
        self.adapter.refresh("layout")

    def tearDown(self):
        self.journal.close()
        self.directory.cleanup()

    def make_adapter(self):
        return WledAdapter(AdapterConfig("strip", "wled"), journal=self.journal,
            transport=WledTransport(self.binding, clock=self.fake.clock, wait=self.fake.clock.advance))

    def frame(self):
        layout = self.adapter.read_layout()
        return ColourFrame(0, PlaySettings(), tuple(Sample(p["id"], dict(hue=0, sat=100))
                           for p in layout.path["points"]), layout.revision)

    def uncertain(self):
        self.binding.pending = True
        self.assertRefused("ambiguous-command", lambda: self.adapter.apply_colours(self.frame()))
        return self.adapter.quarantine_status()

    def finish_relaxation(self):
        attempt = self.binding.last_attempt
        self.fake.clock.advance(max(0, attempt.drain_until-self.fake.clock().mono))
        self.assertFalse(self.adapter.reconcile())  # abort starts S, no read
        self.assertEqual(attempt.aborts, 1)
        self.fake.clock.advance(3)
        self.assertTrue(self.adapter.reconcile())
        self.binding.pending = False

    def test_drain_keeps_single_lane_and_late_reply_reclassifies_without_publication(self):
        pending = self.uncertain()
        before = len(self.fake.requests)
        self.assertFalse(self.adapter.reconcile())
        self.adapter.refresh("effect-list", force=True)
        self.assertEqual(len(self.fake.requests), before)
        self.binding.last_attempt.reply(b'{"success":true}')
        status = self.adapter.dispatch_status()
        self.assertEqual((status.outcome, status.cancelled), ("accepted", True))
        self.assertEqual(status.reclassified, ((pending.writes[0], "accepted"),))
        self.assertIsNotNone(self.adapter.quarantine_status())
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertFalse(self.adapter.reconcile())  # reply alone is not a barrier
        self.fake.clock.advance(33)
        self.assertTrue(self.adapter.reconcile())
        self.assertEqual(self.adapter.recovery_status()["clearance"]["method"], "cleared by relaxation")
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertEqual(len([r for r in self.fake.requests if r[1] == "POST"]), 1)

    def test_late_application_refusal_is_classified_per_dispatch(self):
        self.uncertain()
        self.binding.last_attempt.reply({"error": 3})
        self.assertEqual(self.adapter.dispatch_status().outcome, "definitely-rejected")
        self.assertTrue(self.adapter.observe().ambiguous)

    def test_malformed_late_reply_stays_uncertain_and_quarantined(self):
        self.uncertain()
        self.binding.last_attempt.reply({"success": False})
        self.assertEqual(self.adapter.dispatch_status().outcome, "uncertain")
        self.assertTrue(self.adapter.observe().ambiguous)
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_D_30_abort_then_S_3_and_full_evidence_started_after_window(self):
        self.uncertain()
        before = len(self.fake.requests)
        attempt = self.binding.last_attempt
        self.fake.clock.advance(29.999)
        self.assertFalse(self.adapter.reconcile())
        self.assertEqual(attempt.aborts, 0)
        self.assertEqual(len(self.fake.requests), before)
        self.fake.clock.advance(attempt.drain_until-self.fake.clock().mono)
        self.assertFalse(self.adapter.reconcile())
        closed = self.fake.clock().mono
        self.assertEqual(attempt.aborts, 1)
        self.fake.clock.advance(2.999)
        self.assertFalse(self.adapter.reconcile())
        self.assertEqual(len(self.fake.requests), before)
        self.fake.clock.advance(closed+3-self.fake.clock().mono)
        self.assertTrue(self.adapter.reconcile())
        reads = self.fake.requests[before:]
        self.assertEqual([r[2] for r in reads], ["/json/si", "/ledmap.json", "/json/si"])
        self.assertTrue(all(r[0] >= closed + 3 for r in reads))
        self.assertEqual(self.journal.load()["last_clearance"]["method"], "cleared by relaxation")

    def test_unverified_close_or_incomplete_evidence_cannot_clear(self):
        self.uncertain()
        attempt = self.binding.last_attempt
        self.fake.clock.advance(30)
        self.adapter.reconcile()
        self.fake.clock.advance(3)
        attempt.closure_verified = False
        self.assertFalse(self.adapter.reconcile())
        attempt.closure_verified = True
        bri = self.fake.state.pop("bri")
        self.assertFalse(self.adapter.reconcile())
        self.fake.state["bri"] = bri
        self.assertTrue(self.adapter.reconcile())

    def test_external_owner_and_new_epoch_block_clearance(self):
        self.uncertain()
        self.fake.clock.advance(30)
        self.adapter.reconcile()
        self.fake.clock.advance(3)
        self.fake.info["live"] = True
        self.assertFalse(self.adapter.reconcile())
        self.assertEqual(self.adapter.truth().connection["blocked"], "syncing")
        self.fake.info["live"] = False
        def changed(method, path, body):
            if path == "/json/si":
                self.adapter._epoch += 1
                self.adapter._quarantine = replace(self.adapter._quarantine, epoch=self.adapter._epoch)
        self.fake.hook = changed
        self.assertFalse(self.adapter.reconcile())
        self.assertTrue(self.adapter.observe().ambiguous)

    def test_crash_before_timeout_restores_pending_and_restarts_delay_not_monotonic_time(self):
        self.fake.clock.advance(10000)
        self.adapter.refresh("layout", force=True)
        self.binding.crash = True
        with self.assertRaises(SystemExit):
            self.adapter.apply_colours(self.frame())
        saved = self.journal.load()
        self.assertEqual(saved["pending"]["outcome"], "uncertain")
        self.assertEqual(saved["sequence"], 1)
        self.journal.close()
        self.journal = RecoveryJournal(self.path)
        self.fake.clock = ManualClock(wall=50, mono=0)
        self.binding = ControlledBinding(self.fake)
        restored = self.make_adapter()
        self.assertTrue(restored.observe().ambiguous)
        self.assertIsNone(restored.read_frame()["frame"])
        self.fake.clock.advance(35.999)
        self.assertFalse(restored.reconcile())
        self.fake.clock.advance(.001)
        self.assertTrue(restored.reconcile())
        self.assertIsNone(restored.read_frame()["frame"])
        previous = restored.recovery_status()["epoch"]
        restored.set_power(False)
        self.assertGreater(self.journal.load()["epoch"], previous)
        self.assertGreater(restored.dispatch_status().writes[-1], 1)

    def test_clean_restart_preserves_epoch_and_dispatch_sequence(self):
        self.adapter.set_power(False)
        previous = self.journal.load()
        self.assertIsNone(previous["pending"])
        self.journal.close()
        self.journal = RecoveryJournal(self.path)
        self.binding = ControlledBinding(self.fake)
        restored = self.make_adapter()
        restored.refresh("health")
        restored.set_power(True)
        self.assertGreater(self.journal.load()["epoch"], previous["epoch"])
        self.assertGreater(restored.dispatch_status().writes[-1], previous["sequence"])

    def test_adapter_construction_uses_only_cached_journal_and_no_io(self):
        with patch.object(self.journal, "save", side_effect=AssertionError("no storage writes")), patch.object(
                socket, "socket", side_effect=AssertionError("no sockets")):
            restored = self.make_adapter()
        self.assertIsNone(restored.quarantine_status())

    def test_pretransmission_persistence_failure_prevents_all_request_bytes(self):
        before = len([r for r in self.fake.requests if r[1] == "POST"])
        with patch.object(self.journal, "save", side_effect=OSError()):
            self.assertRefused("ambiguous-command", lambda: self.adapter.apply_colours(self.frame()))
        self.assertEqual(len([r for r in self.fake.requests if r[1] == "POST"]), before)
        self.assertTrue(self.adapter.recovery_status()["storage_failed"])
        self.assertTrue(self.adapter.observe().ambiguous)

    def test_journal_io_holds_no_snapshot_lock_and_stop_cancels_before_disk_finishes(self):
        entered, release, cancelled = threading.Event(), threading.Event(), threading.Event()
        save = self.journal.save
        errors = []
        def delayed(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            return save(*args, **kwargs)
        def write():
            try: self.adapter.apply_colours(self.frame())
            except AdapterError as error: errors.append(error.word)
        def cancel():
            self.adapter.cancel()
            self.adapter.observe()
            self.adapter.read_frame()
            cancelled.set()
        with patch.object(self.journal, "save", side_effect=delayed):
            writer = threading.Thread(target=write)
            reader = threading.Thread(target=cancel)
            writer.start()
            try:
                self.assertTrue(entered.wait(5))
                reader.start()
                self.assertTrue(cancelled.wait(5))
            finally:
                release.set()
                writer.join(5)
                reader.join(5)
        self.assertFalse(writer.is_alive() or reader.is_alive())
        self.assertEqual(errors, ["stale"])
        self.assertFalse(any(r[1] == "POST" for r in self.fake.requests))

    def test_durable_commit_must_finish_before_original_dispatch_deadline(self):
        save = self.journal.save
        def late(*args, **kwargs):
            self.fake.clock.advance(3)
            return save(*args, **kwargs)
        with patch.object(self.journal, "save", side_effect=late):
            self.assertRefused("ambiguous-command", lambda: self.adapter.apply_colours(self.frame()))
        self.assertTrue(self.adapter.recovery_status()["storage_failed"])
        self.assertFalse(any(r[1] == "POST" for r in self.fake.requests))

    def test_ownership_guard_revalidated_after_durable_mark_before_handoff(self):
        save = self.journal.save
        def guard_lost(*args, **kwargs):
            result = save(*args, **kwargs)
            self.adapter._obs = replace(self.adapter.observe(), guard_known=False)
            return result
        with patch.object(self.journal, "save", side_effect=guard_lost):
            self.assertRefused("sync-unknown", lambda: self.adapter.apply_colours(self.frame()))
        self.assertFalse(any(r[1] == "POST" for r in self.fake.requests))
        self.assertEqual(self.adapter.dispatch_status().outcome, "not-sent")

    def test_spacing_is_charged_at_handoff_after_variable_durable_latency(self):
        save, delays = self.journal.save, [.75]
        def delayed(value, **kwargs):
            if value["pending"] is not None and delays:
                self.fake.clock.advance(delays.pop())
            return save(value, **kwargs)
        with patch.object(self.journal, "save", side_effect=delayed):
            self.adapter.apply_colours(self.frame())
            self.adapter.apply_colours(self.frame())
        writes = [r for r in self.fake.requests if r[1] == "POST"]
        self.assertGreaterEqual(writes[-1][0]-writes[-2][0], 1)
        self.assertTrue(all(b[0]-a[0] >= .5 for a, b in zip(self.fake.requests, self.fake.requests[1:])))

    def test_suspected_late_control_write_requarantines_and_persists_disabled_profile(self):
        self.uncertain()
        self.fake.state["bri"] = 22
        self.finish_relaxation()
        self.adapter.set_power(False)
        before = len([r for r in self.fake.requests if r[1] == "POST"])
        # This matches the old command, contradicts current off, and does not
        # claim whether a person or the old request actually caused it.
        self.fake.state.update(on=True, bri=204)
        self.fake.state["seg"][0].update(on=True, bri=255)
        self.fake.clock.advance(10)
        self.adapter.refresh("health")
        self.assertTrue(self.adapter.recovery_status()["suspected_late_write"])
        self.assertTrue(self.adapter.observe().ambiguous)
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertEqual(len([r for r in self.fake.requests if r[1] == "POST"]), before)
        self.fake.clock.advance(3600)
        self.assertFalse(self.adapter.reconcile())
        self.journal.close()
        self.journal = RecoveryJournal(self.path)
        self.binding = ControlledBinding(self.fake)
        restored = self.make_adapter()
        self.assertTrue(restored.recovery_status()["relaxation_disabled"])
        self.fake.clock.advance(36)
        self.assertFalse(restored.reconcile())

    def test_pixels_are_unobservable_and_never_fabricate_receipt_or_late_write_match(self):
        self.adapter.apply_colours(self.frame())
        self.uncertain()  # steady i-only frame
        self.assertEqual(self.journal.load()["commands"][0]["controls"], {"seg": [{"id": 0}]})
        self.finish_relaxation()
        self.fake.pixels[0] = (1, 2, 3)
        self.fake.clock.advance(10)
        self.adapter.refresh("health")
        self.assertFalse(self.adapter.recovery_status()["suspected_late_write"])
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_diagnostic_window_expires_without_extending_execution_lifetime_claim(self):
        self.uncertain()
        self.fake.state["bri"] = 22
        self.finish_relaxation()
        self.fake.clock.advance(600.001)
        self.fake.state["bri"] = 204
        self.adapter.refresh("health")
        self.assertFalse(self.adapter.recovery_status()["suspected_late_write"])

    def test_unknown_profile_and_untrusted_or_missing_journal_fail_closed(self):
        self.assertRefused("unsupported", lambda: WledAdapter(AdapterConfig("strip", "wled"),
            transport=WledTransport(WledHttpBinding())))
        saved = self.journal.load()
        self.journal.save(dict(saved, binding="0" * 64))
        self.assertRefused("ambiguous-command", self.make_adapter)
        missing = self.path.with_name("missing.json")
        self.assertRefused("ambiguous-command", lambda: RecoveryJournal(missing))

    def test_numeric_peer_retargeting_cannot_reuse_old_recovery_binding(self):
        self.binding.port = 81
        self.assertRefused("ambiguous-command", self.make_adapter)

    def test_journal_permissions_symlinks_lock_and_atomic_write_order(self):
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertRefused("ambiguous-command", lambda: RecoveryJournal(self.path))
        symlink = self.path.with_name("alias.json")
        symlink.symlink_to(self.path)
        self.assertRefused("ambiguous-command", lambda: RecoveryJournal(symlink))
        events = []
        fsync, replace_file = os.fsync, os.replace
        def sync(fd):
            events.append("fsync")
            return fsync(fd)
        def replace_path(*args):
            events.append("replace")
            return replace_file(*args)
        with patch("service.adapters.wled_io.os.fsync", side_effect=sync), patch(
                "service.adapters.wled_io.os.replace", side_effect=replace_path):
            self.journal.save(self.journal.load())
        self.assertEqual(events, ["fsync", "replace", "fsync"])


class SocketStub:
    def __init__(self, response=None, *, block_at_eof=False, release_on_shutdown=True):
        self.response = response
        self.block_at_eof = block_at_eof
        self.release_on_shutdown = release_on_shutdown
        self.released = threading.Event()
        self.receiving = threading.Event()
        self.options = []
        self.sent = []
        self.connected = []
        self.closed = False
        self.events = []
        self.shutdown_threads = []
        self.close_threads = []

    def setsockopt(self, level, option, value):
        self.options.append((level, option, value))
        self.events.append("linger-set")

    def getsockopt(self, *args):
        self.events.append("linger-verified")
        return self.options[-1][2]

    def settimeout(self, value):
        pass

    def connect(self, address):
        self.events.append("connect")
        self.connected.append(address)

    def sendall(self, value):
        self.sent.append(value)

    def recv(self, size):
        if self.response is None or self.block_at_eof and not self.response:
            self.receiving.set()
            if not self.released.wait(5):
                raise AssertionError("barrier timed out")
            return b""
        value, self.response = self.response[:size], self.response[size:]
        return value

    def shutdown(self, how):
        self.events.append(("shutdown", how))
        self.shutdown_threads.append(threading.current_thread())
        if self.release_on_shutdown:
            self.released.set()

    def close(self):
        self.events.append("close")
        self.close_threads.append(threading.current_thread())
        self.closed = True

    def fileno(self):
        return -1 if self.closed else 51


class DirectHttpTests(ErrorAssertions, unittest.TestCase):
    def test_unverified_socket_linger_refuses_before_connect_or_transmission(self):
        from service.adapters.wled import WledNotSent
        clock = ManualClock()
        binding = WledHttpBinding(mono=lambda: clock().mono)
        sock = SocketStub(b'HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n')
        sock.getsockopt = lambda *args: struct.pack("ii", 0, 0)
        with patch("service.adapters.wled_io.socket.socket", return_value=sock):
            with self.assertRaises(WledNotSent):
                binding("GET", "/json/si", deadline=3, is_current=lambda: True)
        self.assertEqual(sock.connected, [])
        self.assertEqual(sock.sent, [])
        self.assertTrue(sock.closed)

    def test_loopback_socket_linger_roundtrip_and_abortive_peer_reset(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
        except PermissionError:
            listener.close()
            self.skipTest("loopback bind unavailable in this sandbox")
        entered, reset = threading.Event(), threading.Event()
        errors = []
        def serve():
            try:
                listener.settimeout(5)
                connection, _ = listener.accept()
                with connection:
                    connection.settimeout(5)
                    request = bytearray()
                    while b"\r\n\r\n" not in request:
                        request.extend(connection.recv(4096))
                    head, body = bytes(request).split(b"\r\n\r\n", 1)
                    size = next(int(line.split(b":", 1)[1]) for line in head.split(b"\r\n")
                                if line.startswith(b"Content-Length:"))
                    while len(body) < size:
                        body += connection.recv(size-len(body))
                    entered.set()
                    try:
                        connection.recv(1)
                    except ConnectionResetError:
                        reset.set()
            except Exception:
                errors.append("loopback-server")
        server = threading.Thread(target=serve)
        server.start()
        binding = WledHttpBinding(port=listener.getsockname()[1])
        attempt = _HttpAttempt(binding, "POST", "/json/state", {"on": False, "seg": [{"id": 0, "on": False}]},
                               time.monotonic()+3, lambda: True)
        try:
            self.assertTrue(entered.wait(5))
            self.assertTrue(attempt.linger_verified)
            attempt.abort()
            self.assertTrue(reset.wait(5))
            self.assertTrue(attempt.closure_verified)
        finally:
            attempt.abort()
            listener.close()
            server.join(5)
            attempt._thread.join(5)
        self.assertFalse(server.is_alive() or attempt._thread.is_alive())
        self.assertEqual(errors, [])

    def test_socket_linger_verified_at_open_abort_closes_descriptor_no_wrappers_or_reuse(self):
        for response in (None, b'HTTP/1.1 200 OK\r\n',
                         b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{'):
            with self.subTest(response=response):
                clock = ManualClock()
                binding = WledHttpBinding(mono=lambda: clock().mono)
                sock = SocketStub(response, block_at_eof=True)
                with patch("service.adapters.wled_io.socket.socket", return_value=sock) as factory:
                    attempt = _HttpAttempt(binding, "POST", "/json/state", {"on": False, "seg": [{"id": 0, "on": False}]},
                                           3, lambda: True)
                    try:
                        self.assertTrue(sock.receiving.wait(5))
                        with self.assertRaises(WledPending):
                            attempt.wait(0)
                        self.assertFalse(sock.closed)
                        self.assertEqual(attempt.drain_until, 33)
                        self.assertEqual(sock.events[:3], ["linger-set", "linger-verified", "connect"])
                        self.assertEqual(sock.options, [(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))])
                        clock.advance(33)
                        attempt.abort()
                        self.assertTrue(attempt.closure_verified)
                        self.assertFalse(attempt.abort_fallback_close)
                        self.assertEqual(sock.fileno(), -1)
                        self.assertEqual(attempt.closed_at, 33)
                        self.assertEqual(factory.call_count, 1)
                        self.assertEqual(sock.connected, [("127.0.0.1", 80)])
                        self.assertEqual(sock.events[-2:], [("shutdown", socket.SHUT_RD), "close"])
                        self.assertEqual(sock.shutdown_threads, [threading.current_thread()])
                        self.assertEqual(sock.close_threads, [attempt._thread])
                        attempt._thread.join(5)
                        self.assertFalse(attempt._thread.is_alive())
                        attempt.abort()
                        self.assertEqual(sock.events.count(("shutdown", socket.SHUT_RD)), 1)
                        self.assertEqual(sock.events.count("close"), 1)
                        with self.assertRaises(TimeoutError):
                            attempt.result()
                    finally:
                        attempt.abort()
                        sock.released.set()
                        attempt._thread.join(5)

    def test_abort_before_recv_keeps_fd_until_request_thread_close_and_then_verifies(self):
        sock = SocketStub()
        at_recv, allow_recv = threading.Event(), threading.Event()
        waiting, allow_wait = threading.Event(), threading.Event()
        at_close, allow_close = threading.Event(), threading.Event()
        errors, evidence = [], []
        recv, close = sock.recv, sock.close

        def delayed_recv(size):
            at_recv.set()
            if not allow_recv.wait(5):
                errors.append("recv barrier timed out")
            return recv(size)

        def delayed_close():
            at_close.set()
            if not allow_close.wait(5):
                errors.append("close barrier timed out")
            close()

        sock.recv, sock.close = delayed_recv, delayed_close
        with patch("service.adapters.wled_io.socket.socket", return_value=sock):
            attempt = _HttpAttempt(WledHttpBinding(), "GET", "/json/si", None,
                                   time.monotonic()+3, lambda: True)
            wait = attempt._done.wait

            def bounded_wait(timeout):
                self.assertEqual(timeout, 1)
                waiting.set()
                if not allow_wait.wait(5):
                    errors.append("abort wait barrier timed out")
                return wait(0)

            def abort():
                try:
                    attempt.abort()
                except Exception as error:
                    errors.append(error)

            attempt.add_done_callback(lambda done: evidence.append(
                (done.closure_verified, done.closed_at, sock.fileno(), done.abort_fallback_close)))
            aborter = threading.Thread(target=abort)
            with patch.object(attempt._done, "wait", side_effect=bounded_wait):
                try:
                    self.assertTrue(at_recv.wait(5))
                    aborter.start()
                    self.assertTrue(waiting.wait(5))
                    acquired = attempt._mutex.acquire(blocking=False)
                    if acquired:
                        attempt._mutex.release()
                    self.assertTrue(acquired, "abort wait must release the mutex")
                    self.assertEqual(sock.events[-1], ("shutdown", socket.SHUT_RD))
                    self.assertEqual(sock.fileno(), 51)
                    self.assertFalse(attempt.closure_verified or attempt._done.is_set())
                    allow_recv.set()
                    self.assertTrue(at_close.wait(5))
                    self.assertEqual(sock.fileno(), 51)
                    self.assertFalse(attempt.closure_verified or attempt._done.is_set())
                    self.assertIsNone(attempt.closed_at)
                    allow_close.set()
                    self.assertTrue(wait(5))
                finally:
                    allow_recv.set()
                    allow_close.set()
                    allow_wait.set()
                    if aborter.ident is not None:
                        aborter.join(5)
                    attempt._thread.join(5)
                    attempt.abort()
        self.assertFalse(aborter.is_alive() or attempt._thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(sock.events[-2:], [("shutdown", socket.SHUT_RD), "close"])
        self.assertEqual(sock.shutdown_threads, [aborter])
        self.assertEqual(sock.close_threads, [attempt._thread])
        self.assertEqual(evidence, [(True, attempt.closed_at, -1, False)])
        with self.assertRaises(TimeoutError):
            attempt.result()

    def test_abort_fallback_closes_only_after_bounded_wait_and_records_evidence(self):
        sock = SocketStub(release_on_shutdown=False)
        waiting, expire = threading.Event(), threading.Event()
        errors, evidence = [], []
        with patch("service.adapters.wled_io.socket.socket", return_value=sock):
            attempt = _HttpAttempt(WledHttpBinding(), "GET", "/json/si", None,
                                   time.monotonic()+3, lambda: True)

            def bounded_wait(timeout):
                self.assertEqual(timeout, 1)
                waiting.set()
                if not expire.wait(5):
                    errors.append("fallback wait barrier timed out")
                return False  # Controlled expiry while the request is stuck.

            def abort():
                try:
                    attempt.abort()
                except Exception as error:
                    errors.append(error)

            attempt.add_done_callback(lambda done: evidence.append(
                (done.abort_fallback_close, done.closure_verified, sock.fileno())))
            aborter = threading.Thread(target=abort)
            with patch.object(attempt._done, "wait", side_effect=bounded_wait):
                try:
                    self.assertTrue(sock.receiving.wait(5))
                    aborter.start()
                    self.assertTrue(waiting.wait(5))
                    self.assertFalse(sock.closed or attempt.abort_fallback_close or attempt.closure_verified)
                    self.assertIsNone(attempt.closed_at)
                    expire.set()
                    aborter.join(5)
                    self.assertFalse(aborter.is_alive())
                    self.assertTrue(attempt._thread.is_alive())
                    self.assertEqual(evidence, [(True, True, -1)])
                    self.assertTrue(attempt._done.is_set())
                    attempt.abort()
                finally:
                    expire.set()
                    sock.released.set()
                    if aborter.ident is not None:
                        aborter.join(5)
                    attempt._thread.join(5)
                    attempt.abort()
        self.assertFalse(aborter.is_alive() or attempt._thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(sock.events[-2:], [("shutdown", socket.SHUT_RD), "close"])
        self.assertEqual(sock.shutdown_threads, [aborter])
        self.assertEqual(sock.close_threads, [aborter])
        with self.assertRaises(TimeoutError):
            attempt.result()

    def test_request_thread_abort_closes_directly_without_waiting_on_itself(self):
        sock = SocketStub()
        entered, proceed = threading.Event(), threading.Event()
        errors = []

        def response(attempt, wire):
            entered.set()
            if not proceed.wait(5):
                errors.append("self-abort barrier timed out")
            attempt.abort()
            return b'{"success":true}'  # An aborted request cannot publish it.

        with patch("service.adapters.wled_io.socket.socket", return_value=sock), patch.object(
                _HttpAttempt, "_response", response):
            attempt = _HttpAttempt(WledHttpBinding(), "GET", "/json/si", None,
                                   time.monotonic()+3, lambda: True)
            wait = attempt._done.wait
            with patch.object(attempt._done, "wait", side_effect=AssertionError("self-wait")) as waiter:
                try:
                    self.assertTrue(entered.wait(5))
                    proceed.set()
                    self.assertTrue(wait(5))
                finally:
                    proceed.set()
                    attempt._thread.join(5)
                    attempt.abort()
                waiter.assert_not_called()
        self.assertFalse(attempt._thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(sock.events[-2:], [("shutdown", socket.SHUT_RD), "close"])
        self.assertEqual(sock.shutdown_threads, [attempt._thread])
        self.assertEqual(sock.close_threads, [attempt._thread])
        self.assertTrue(attempt.closure_verified)
        self.assertFalse(attempt.abort_fallback_close)
        self.assertIsNone(attempt._value)
        with self.assertRaises(TimeoutError):
            attempt.result()

    def test_shutdown_error_still_closes_unconnected_socket_without_transmission(self):
        from service.adapters.wled import WledNotSent
        clock = ManualClock()
        binding = WledHttpBinding(mono=lambda: clock().mono)
        sock = SocketStub()
        with patch("service.adapters.wled_io.socket.socket", return_value=sock), patch.object(
                sock, "connect", side_effect=OSError("synthetic connect failure")), patch.object(
                sock, "shutdown", side_effect=OSError("synthetic unconnected socket")) as shutdown:
            with self.assertRaises(WledNotSent):
                binding("GET", "/json/si", deadline=3, is_current=lambda: True)
            binding.last_attempt._thread.join(5)
            self.assertFalse(binding.last_attempt._thread.is_alive())
            shutdown.assert_called_once_with(socket.SHUT_RD)
            self.assertEqual(sock.events.count("close"), 1)
            self.assertTrue(binding.last_attempt.closure_verified)
            self.assertEqual(sock.fileno(), -1)
            self.assertEqual(sock.sent, [])

    def test_http_success_redirect_throttle_and_malformed_bodies_never_retry(self):
        from service.adapters.wled import WledThrottle
        for response, error in ((b'HTTP/1.1 200 OK\r\nContent-Length: 16\r\n\r\n{"success":true}', None),
                (b'HTTP/1.1 302 Found\r\nContent-Length: 0\r\nLocation: /json/cfg\r\n\r\n', ValueError),
                (b'HTTP/1.1 429 Rate\r\nContent-Length: 0\r\nRetry-After: 2\r\n\r\n', WledThrottle),
                (b'HTTP/1.1 200 OK\r\nContent-Length: 0\r\nContent-Length: 1\r\n\r\n', ValueError)):
            with self.subTest(error=error):
                clock = ManualClock()
                binding = WledHttpBinding(mono=lambda: clock().mono)
                sock = SocketStub(response)
                with patch("service.adapters.wled_io.socket.socket", return_value=sock) as factory:
                    if error:
                        with self.assertRaises(error):
                            binding("GET", "/json/si", deadline=3, is_current=lambda: True)
                    else:
                        self.assertEqual(binding("GET", "/json/si", deadline=3, is_current=lambda: True), b'{"success":true}')
                    self.assertEqual(factory.call_count, 1)
                    self.assertTrue(sock.closed)
                    self.assertEqual(sock.events[-2:], [("shutdown", socket.SHUT_RD), "close"])
                    self.assertEqual(sock.close_threads, [binding.last_attempt._thread])
                    self.assertIn(b"Connection: close\r\n", sock.sent[0])


if __name__ == "__main__":
    unittest.main()
