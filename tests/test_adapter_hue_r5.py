"""Round 5: deterministic concurrent CLIP echoes and crash-recovery regressions.

All resources are synthetic. Live event workers use an in-memory stream; the
transport recovery tests use the production worker with a controlled TLS peer.
"""

from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import errno
import json
import os
from pathlib import Path
import queue
import tempfile
import threading
import unittest
from unittest.mock import patch

from service.adapters.base import AdapterConfig, AdapterError
from service.adapters.hue import ClipReply, HueAdapter, HueBridge, HueHTTPS, HueRecoveryJournal
from fakes.hue_bridge_fake import HueBridgeFake, HueTLSFake, make_hue, resource_id, ref
from test_adapter_hue import frame_for
from test_adapter_hue_recovery import DeferredHTTPS
from fakes.hue_calls import call as _call, last_result
from test_adapter_interface import ErrorAssertions


class LiveEvents:
    """Pump actual ingest_event on its dedicated thread; acknowledge commits.

    A PUT hook waits for its echo to be ingested before the reply returns. This
    proves the race without relying on sleeps or the host's scheduling speed.
    """

    def __init__(self, case, fake, bridge, count):
        self.case, self.bridge = case, bridge
        self.queue = queue.Queue()
        self.done = threading.Event()
        self.serial = 0
        def source(**kwargs):
            while True:
                event = self.queue.get(timeout=3)
                if event is None:
                    return
                yield event
        fake.events.source = source
        original = bridge.ingest_event
        def ingest(*args):
            try:
                original(*args)
            finally:
                self.done.set()
        self.patch = patch.object(bridge, "ingest_event", side_effect=ingest)
        self.patch.start()
        self.worker = threading.Thread(target=lambda: bridge.pump_events(limit=count))
        self.worker.start()
        case.addCleanup(self.close)

    def publish(self, update, *, kind="update"):
        self.serial += 1
        self.done.clear()
        self.queue.put((f"live-{self.serial}", [dict(type=kind, data=[deepcopy(update)])]))
        self.case.assertTrue(self.done.wait(2), "event worker watchdog")

    def close(self):
        self.queue.put(None)
        self.worker.join(3)
        self.patch.stop()
        self.case.assertFalse(self.worker.is_alive())


class HueEchoTests(ErrorAssertions, unittest.TestCase):
    def setUp(self):
        self.adapter, self.fake, self.bridge = make_hue()
        self.addCleanup(self.bridge.close)
        _call(self.adapter, 'refresh', "health")
        _call(self.adapter, 'refresh', "layout")

    def echo_writes(self, stream):
        def echo(method, path):
            if method == "PUT":
                stream.publish(dict(id=path.rsplit("/", 1)[-1], type="light",
                                    **deepcopy(self.fake.commands[-1].fields)))
        self.fake.after_request = echo

    def test_three_member_stop_with_live_in_flight_echoes(self):
        stream = LiveEvents(self, self.fake, self.bridge, 3)
        self.echo_writes(stream)
        generation = self.adapter._generation
        _call(self.adapter, 'set_power', False)
        self.assertEqual([c.element for c in self.fake.commands], [0, 1, 2])
        self.assertTrue(all(c.fields["on"]["on"] is False for c in self.fake.commands))
        self.assertEqual(last_result(self.adapter).outcome, "accepted")
        self.assertEqual(self.adapter._generation, generation + 2)

    def waiting_look(self, update, *, foreign=False):
        # An acknowledged command remains correlatable while a newer look waits.
        _call(self.adapter, 'set_power', True, colour={"ct": 370})
        lock, queued = threading.Lock(), threading.Event()
        class Lock:
            def acquire(inner, **kwargs):
                queued.set()
                return lock.acquire(**kwargs)
            def release(inner):
                lock.release()
        self.adapter._control_lock = Lock()
        errors = []
        def look():
            try:
                _call(self.adapter, 'set_power', True, colour={"ct": 400})
            except AdapterError as error:
                errors.append(error.word)
        stream = LiveEvents(self, self.fake, self.bridge, 1)
        lock.acquire()
        worker = threading.Thread(target=look)
        worker.start()
        try:
            self.assertTrue(queued.wait(2))
            stream.publish(update)
        finally:
            lock.release()
            worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, ["deadline-exceeded"] if foreign else [])
        self.assertEqual(len(self.fake.commands), 3 if foreign else 6)

    def test_waiting_look_survives_live_just_acknowledged_echo(self):
        self.waiting_look(dict(id=resource_id(202), type="light", on=dict(on=True),
                               color_temperature=dict(mirek=370)))

    def test_foreign_change_still_discards_a_waiting_look(self):
        self.waiting_look(dict(id=resource_id(202), type="light", on=dict(on=False)), foreign=True)

    def test_playback_generation_alone_does_not_invalidate_a_look(self):
        def playback(method, path):
            if method == "PUT":
                self.adapter._generation += 1
        self.fake.after_request = playback
        _call(self.adapter, 'set_power', False)
        self.assertEqual(len(self.fake.commands), 3)

    def test_foreign_change_aborts_the_rest_of_an_in_flight_look(self):
        stream = LiveEvents(self, self.fake, self.bridge, 1)
        self.fake.after_request = lambda method, path: stream.publish(
            dict(id=resource_id(200), type="light", on=dict(on=True))) if method == "PUT" else None
        self.assertRefused("sync-unknown", lambda: _call(self.adapter, 'set_power', False))
        self.assertEqual(len(self.fake.commands), 1)

    def test_sparse_older_command_echo_remains_plausible_during_its_transition(self):
        _call(self.adapter, 'set_power', True, colour={"ct": 370}, transition=10)
        _call(self.adapter, 'set_power', True, colour={"ct": 400}, transition=10)
        before = self.adapter._generation
        self.fake.event(self.bridge, dict(id=resource_id(200), type="light", color_temperature=dict(mirek=370)))
        self.assertEqual(self.adapter._generation, before)

    def test_acknowledged_partial_command_keeps_its_plausible_echo_history(self):
        self.fake.write_reply = lambda identity: ClipReply(207, dict(
            errors=[dict(description="synthetic unrecognised delivery warning")],
            data=[dict(rid=identity, rtype="light")]))
        with self.assertLogs("service.adapters.hue", level="WARNING"):
            self.assertRefused("device-unreachable", lambda: _call(self.adapter, 'set_power', True, colour={"ct": 370}))
        self.assertEqual(len(self.fake.commands), 1)
        before = self.adapter._generation
        self.fake.event(self.bridge, dict(id=resource_id(200), type="light", color_temperature=dict(mirek=370)))
        self.assertEqual(self.adapter._generation, before)

    def test_resource_fields_expiry_and_event_kind_all_bound_echo_matching(self):
        cases = (
            (dict(id=resource_id(201), type="light", color_temperature=dict(mirek=370)), 0, "update"),
            (dict(id=resource_id(200), type="light", on=dict(on=False)), 0, "update"),
            (dict(id=resource_id(200), type="light", dimming=dict(brightness=50)), 0, "update"),
            (dict(id=resource_id(200), type="light", on=dict(on=True)), 13, "update"),
            (dict(id=resource_id(200), type="light", on=dict(on=True)), 0, "delete"),
        )
        for update, delay, kind in cases:
            with self.subTest(update=update, delay=delay, kind=kind):
                self.adapter._commands.clear()
                self.adapter._remember_command(99, resource_id(200),
                    dict(on=dict(on=True), color_temperature=dict(mirek=370), dynamics=dict(duration=10000)))
                self.fake.clock.advance(delay)
                before = self.adapter._generation
                self.fake.event(self.bridge, update, kind=kind)
                self.assertGreater(self.adapter._generation, before)

    def test_command_history_is_bounded_and_definite_refusal_removes_the_candidate(self):
        for serial in range(300):
            self.adapter._remember_command(serial, resource_id(200), dict(on=dict(on=True)))
        self.assertEqual(len(self.adapter._commands), 256)
        self.adapter._commands.clear()
        self.fake.timeout_before_write = True
        self.assertRefused("device-unreachable", lambda: _call(self.adapter, 'set_power', False))
        self.assertEqual(self.adapter._commands, [])

    def test_owned_streaming_modes_during_claim_and_live_frames_do_not_cancel(self):
        stream = LiveEvents(self, self.fake, self.bridge, 5)
        claim = self.fake.claim_if_idle
        def claimed(*args, **kwargs):
            result = claim(*args, **kwargs)
            stream.publish(dict(id=resource_id(200), type="light", mode="streaming"))
            stream.publish(dict(id=self.adapter.binding.area, type="entertainment_configuration",
                                status="active", active_streamer=ref("auth_v1", 700)))
            return result
        self.fake.claim_if_idle = claimed
        def modes():
            for element in self.adapter.binding.elements:
                stream.publish(dict(id=element.light, type="light", mode="streaming"))
        self.fake.before_send = modes
        _call(self.adapter, 'apply_colours', frame_for(self.adapter))
        self.fake.before_send = None
        self.fake.clock.advance(.05)
        _call(self.adapter, 'apply_colours', frame_for(self.adapter))
        self.assertEqual(len(self.fake.frames), 2)
        self.assertIsNotNone(self.adapter.read_frame()["frame"])

    def test_release_mode_and_configuration_echoes_do_not_break_stop(self):
        _call(self.adapter, 'apply_colours', frame_for(self.adapter))
        stream = LiveEvents(self, self.fake, self.bridge, 5)
        release = self.fake.release_if_owned
        def released(*args, **kwargs):
            result = release(*args, **kwargs)
            stream.publish(dict(id=self.adapter.binding.area, type="entertainment_configuration",
                                status="inactive", active_streamer=None))
            stream.publish(dict(id=resource_id(200), type="light", mode="normal"))
            return result
        self.fake.release_if_owned = released
        self.echo_writes(stream)
        _call(self.adapter, 'set_power', False)
        self.assertEqual(len(self.fake.commands), 3)
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_foreign_streaming_mode_and_pending_claim_takeover_cancel_immediately(self):
        before = self.adapter._generation
        self.fake.event(self.bridge, dict(id=resource_id(200), type="light", mode="streaming"))
        self.assertGreater(self.adapter._generation, before)
        def claim(*args, **kwargs):
            self.fake.event(self.bridge, dict(id=resource_id(200), type="light", mode="streaming"))
            self.fake.external()
            self.fake.event(self.bridge, dict(id=self.adapter.binding.area, type="entertainment_configuration",
                                             status="active", active_streamer=ref("auth_v1", 701)))
            return True
        self.fake.claim_if_idle = claim
        self.assertRefused("syncing", lambda: _call(self.adapter, 'apply_colours', frame_for(self.adapter), start=True))
        self.assertEqual(self.fake.frames, [])

    def test_explicit_spatial_start_powers_off_members_once_then_ticks_never_restore(self):
        for light in self.fake.resources["light"]:
            light["on"]["on"] = False
        _call(self.adapter, 'refresh', "current")
        stream = LiveEvents(self, self.fake, self.bridge, 3)
        self.echo_writes(stream)
        _call(self.adapter, 'apply_colours', frame_for(self.adapter), start=True)
        self.assertEqual(len(self.fake.commands), 3)
        self.assertTrue(all(c.fields["on"]["on"] for c in self.fake.commands))
        self.assertTrue(all(s["on"] for s in self.adapter.observed_state))
        self.fake.clock.advance(.05)
        _call(self.adapter, 'apply_colours', frame_for(self.adapter))
        self.assertEqual(len(self.fake.commands), 3)
        self.fake.resources["light"][0]["on"]["on"] = False
        _call(self.adapter, 'refresh', "current")
        self.assertRefused("deadline-exceeded", lambda: _call(self.adapter, 'apply_colours', frame_for(self.adapter)))
        self.assertEqual(len(self.fake.commands), 3)

    def test_strip_x_extremes_accept_one_percent_and_refuse_overhang_beyond_it(self):
        for wire, sign in ((3, -1), (200, 1)):
            for delta, expected in ((.001, "ready"), (.01, "ready"), (.0102, "unavailable")):
                with self.subTest(wire=wire, delta=delta):
                    channel = next(c for c in self.fake.area()["channels"] if c["channel_id"] == wire)
                    channel["position"]["x"] = (0 if sign < 0 else 1) + sign * delta
                    _call(self.adapter, 'refresh', "layout")
                    self.assertEqual(self.adapter.read_layout().status, expected)
                    channel["position"]["x"] = 0 if sign < 0 else 1

    def test_spatial_start_never_powers_members_when_one_on_state_is_unknown(self):
        self.fake.resources["light"][0]["on"]["on"] = False
        self.fake.resources["light"][1].pop("on")
        _call(self.adapter, 'refresh', "current")
        self.assertRefused("device-unreachable", lambda: _call(self.adapter, 'apply_colours', frame_for(self.adapter), start=True))
        self.assertEqual(self.fake.commands, [])
        self.assertEqual(self.fake.frames, [])

    def test_spatial_start_backpressure_precedes_any_power_write(self):
        self.fake.resources["light"][0]["on"]["on"] = False
        _call(self.adapter, 'refresh', "current")
        self.bridge._next_stream = self.fake.clock().mono + 100
        self.assertRefused("deadline-exceeded", lambda: _call(self.adapter, 'apply_colours', frame_for(self.adapter), start=True))
        self.assertEqual(self.fake.commands, [])
        self.assertEqual(self.fake.frames, [])

    def test_two_non_stop_waiters_discard_the_older_look_without_an_epoch_change(self):
        lock = threading.Lock()
        arrivals = [threading.Event(), threading.Event()]
        class Lock:
            count = 0
            def acquire(inner, **kwargs):
                index = inner.count
                inner.count += 1
                arrivals[index].set()
                return lock.acquire(**kwargs)
            def release(inner):
                lock.release()
        self.adapter._control_lock = Lock()
        errors = []
        def look(ct):
            try:
                _call(self.adapter, 'set_power', True, colour={"ct": ct})
            except AdapterError as error:
                errors.append((ct, error.word))
        lock.acquire()
        first = threading.Thread(target=look, args=(370,))
        last = threading.Thread(target=look, args=(400,))
        epoch = self.adapter._queue_epoch
        try:
            first.start()
            self.assertTrue(arrivals[0].wait(2))
            last.start()
            self.assertTrue(arrivals[1].wait(2))
            self.assertEqual(self.adapter._queue_epoch, epoch)
        finally:
            lock.release()
            first.join(3)
            if last.ident is not None:
                last.join(3)
        self.assertFalse(first.is_alive() or last.is_alive())
        self.assertEqual(errors, [(370, "deadline-exceeded")])
        self.assertEqual(len(self.fake.commands), 3)
        self.assertTrue(all(c.fields["color_temperature"]["mirek"] == 400 for c in self.fake.commands))


class HueRecoveryR5Tests(ErrorAssertions, unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="hue-r5-recovery-")
        self.addCleanup(self.directory.cleanup)
        self.adapter, self.fake, old = make_hue()
        old.close()
        self.transport = DeferredHTTPS(self.fake)
        self.journal = HueRecoveryJournal(self.directory.name)
        self.bridge = HueBridge(self.transport, clock=self.fake.clock, wait=self.fake.clock.advance,
                                recovery=self.journal, stream=self.fake)
        self.adapter = HueAdapter(AdapterConfig("area", "hue"), bridge=self.bridge, binding=self.fake.binding)
        self.addCleanup(self.close)
        _call(self.adapter, 'refresh', "health")
        _call(self.adapter, 'refresh', "layout")

    def close(self):
        self.transport.finish.set()
        if self.transport._exchange is not None:
            self.assertTrue(self.transport._exchange.done.wait(2))
        self.bridge.close()

    def test_unchanged_observations_do_not_fsync_but_mutation_markers_do(self):
        with patch("service.adapters.hue.os.fsync", wraps=os.fsync) as sync:
            _call(self.adapter, 'refresh', "current")
            _call(self.adapter, 'refresh', "layout")
            self.assertEqual(sync.call_count, 0)
            self.transport.finish.set()
            _call(self.adapter, 'set_power', False)
            self.assertEqual(sync.call_count, 12)
            sync.reset_mock()
            _call(self.adapter, 'refresh', "health")
            self.assertEqual(sync.call_count, 0)

    def test_status_is_passive_and_never_ready_before_recovery_is_loaded(self):
        self.bridge.close()
        self.bridge = HueBridge(self.transport, clock=self.fake.clock, wait=self.fake.clock.advance,
                                recovery=HueRecoveryJournal(self.directory.name))
        self.adapter = HueAdapter(AdapterConfig("area", "hue"), bridge=self.bridge, binding=self.fake.binding)
        self.bridge.refresh_guard()
        self.adapter._health = self.fake.clock().mono  # shared cached health at startup
        calls = len(self.fake.calls)
        self.assertFalse(self.adapter._recovery_loaded)
        self.assertNotEqual(self.adapter.truth().state, "ready")
        self.assertEqual(len(self.fake.calls), calls)
        self.assertEqual(self.bridge._recovery._locks, {})
        _call(self.adapter, 'refresh', "health")
        self.assertEqual(self.adapter.truth().state, "ready")

    def test_unclosed_crash_marker_uses_new_start_time_then_s_and_full_observation(self):
        dispatch = self.adapter._write_started(fields={"on": {"on": False}}, element=resource_id(200))
        self.adapter._write_finished(dispatch)
        self.assertNotIn("closed", self.journal.load(self.adapter._recovery_key)["pending"][str(dispatch)])
        self.bridge.close()  # release the previous lifetime owner; no command or clearance
        self.fake.clock.mono = 0
        self.bridge = HueBridge(self.transport, clock=self.fake.clock, wait=self.fake.clock.advance,
                                recovery=HueRecoveryJournal(self.directory.name))
        self.adapter = HueAdapter(AdapterConfig("area", "hue"), bridge=self.bridge, binding=self.fake.binding)
        self.fake.clock.advance(4)
        _call(self.adapter, 'reconcile')
        self.assertTrue(self.adapter.observe().ambiguous)
        self.assertEqual(self.adapter._settled_at.get(dispatch), 0)
        self.fake.clock.mono = 5
        dimming = self.fake.resources["light"][1].pop("dimming")
        _call(self.adapter, 'reconcile')
        self.assertTrue(self.adapter.observe().ambiguous)
        self.fake.resources["light"][1]["dimming"] = dimming
        _call(self.adapter, 'reconcile')
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertEqual(self.adapter.recovery_record["result"], "cleared by relaxation")
        self.assertEqual(self.fake.commands, [])
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_slow_healthy_reply_starts_s_at_close_without_adding_a_poll_interval(self):
        self.assertRefused("ambiguous-command", lambda: _call(self.adapter, 'set_power', True, colour={"ct": 370}))
        self.assertTrue(self.transport.entered.is_set())
        self.transport.finish.set()
        self.assertTrue(self.transport._exchange.done.wait(2))
        closed = self.fake.clock().mono
        self.fake.clock.advance(5)
        _call(self.adapter, 'reconcile')
        self.assertEqual(self.adapter._settled_at[1], closed)
        self.assertLess(self.fake.clock().mono, self.adapter._drain_until[1])
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertEqual(self.adapter.late_results[-1].outcome, "accepted")
        self.assertEqual(self.adapter.recovery_record["result"], "cleared by relaxation")
        self.assertEqual(len(self.fake.commands), 1)

    def test_start_and_stop_storage_failures_use_internal_before_transmission(self):
        for light in self.fake.resources["light"]:
            light["on"]["on"] = False
        _call(self.adapter, 'refresh', "current")
        with patch.object(self.journal, "save", side_effect=OSError()):
            self.assertRefused("internal", lambda: _call(self.adapter, 'apply_colours', frame_for(self.adapter), start=True))
        self.assertEqual(self.fake.commands, [])
        self.assertEqual(self.transport.opened, [])
        # A fresh adapter is required after a storage fault; it fails closed.
        self.assertRefused("ambiguous-command", lambda: _call(self.adapter, 'set_power', False))

    def test_spatial_start_claim_storage_failure_is_route_allowed_and_never_sent(self):
        with patch.object(self.journal, "save", side_effect=OSError()):
            self.assertRefused("internal", lambda: _call(self.adapter, 'apply_colours', frame_for(self.adapter), start=True))
        self.assertEqual(self.fake.commands, [])
        self.assertEqual(self.fake.frames, [])
        self.assertFalse(any(c.kind == "claim" for c in self.fake.calls))

    def test_stop_storage_failure_is_route_allowed_and_never_sent(self):
        with patch.object(self.journal, "save", side_effect=OSError()):
            self.assertRefused("internal", lambda: _call(self.adapter, 'set_power', False))
        self.assertEqual(self.fake.commands, [])
        self.assertEqual(self.transport.opened, [])

    def test_storage_failure_after_known_acceptance_keeps_the_known_result(self):
        self.transport.finish.set()
        save = self.journal.save
        def fail_retirement(key, record):
            if record["serial"] and not record["pending"]:
                raise OSError()
            save(key, record)
        with patch.object(self.journal, "save", side_effect=fail_retirement):
            with self.assertRaises(AdapterError) as caught:
                _call(self.adapter, 'set_power', False)
        self.assertEqual(caught.exception.word, "internal")
        self.assertEqual(caught.exception.dispatch.accepted, 1)
        self.assertEqual(caught.exception.dispatch.uncertain, 0)
        self.assertEqual(len(self.fake.commands), 1)
        self.assertTrue(self.adapter.observe().ambiguous)

    def test_secret_scanner_exception_is_only_the_public_synthetic_key(self):
        config = Path(__file__).resolve().parents[1] / ".github/secret_scanning.yml"
        entries = [line.strip() for line in config.read_text().splitlines() if line.strip().startswith("-")]
        self.assertIn('- "tests/fixtures/hue-test-only/server-key.pem"', entries)
        for entry in entries:
            self.assertRegex(entry, r'^- "tests/fixtures/[a-z0-9-]+-test-only/server-key\.pem"$')

    def test_idle_retirement_loads_existing_recovery_instead_of_overwriting_it(self):
        dispatch = self.adapter._write_started(fields={"on": {"on": False}}, element=resource_id(200))
        self.adapter._write_finished(dispatch)
        self.bridge.close()
        self.bridge = HueBridge(self.transport, clock=self.fake.clock, wait=self.fake.clock.advance,
                                recovery=HueRecoveryJournal(self.directory.name))
        self.adapter = HueAdapter(AdapterConfig("area", "hue"), bridge=self.bridge, binding=self.fake.binding)
        self.assertFalse(self.adapter._recovery_loaded)
        self.bridge.close()  # no scheduler tick ran in this process
        journal = HueRecoveryJournal(self.directory.name)
        self.addCleanup(journal.close, self.adapter._recovery_key)
        saved = journal.load(self.adapter._recovery_key)
        self.assertIn(str(dispatch), saved["pending"])
        self.assertTrue(saved["quarantined"])


class HueLoopbackEchoTests(unittest.TestCase):
    def test_three_member_stop_with_production_https_and_live_chunked_sse(self):
        # This is isolated TCP loopback, with the public synthetic CA/key. It
        # cannot discover, address or trust a real bridge. The coordinator can
        # run this class repeatedly outside a sandbox that denies TCP bind.
        tls = HueTLSFake().__enter__()
        self.addCleanup(tls.__exit__, None, None, None)
        model = HueBridgeFake()
        events, ingested, connected = queue.Queue(), threading.Event(), threading.Event()
        errors = []
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *args):
                pass  # never log headers, bodies or credentials
            def do_GET(self):
                if self.path == "/eventstream/clip/v2":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    connected.set()
                    while True:
                        payload = events.get(timeout=5)
                        if payload is None:
                            self.wfile.write(b"0\r\n\r\n")
                            self.wfile.flush()
                            return
                        self.wfile.write(f"{len(payload):x}\r\n".encode() + payload + b"\r\n")
                        self.wfile.flush()
                else:
                    self.reply(model.request("GET", self.path).body)
            def do_PUT(self):
                size = int(self.headers["Content-Length"])
                if not 0 < size <= 131072:
                    raise ValueError("synthetic request bound")
                fields = json.loads(self.rfile.read(size))
                reply = model.request("PUT", self.path, fields)
                update = dict(id=self.path.rsplit("/", 1)[-1], type="light", **fields)
                payload = json.dumps([dict(type="update", data=[update])]).encode()
                ingested.clear()
                events.put(f"id: loopback-{len(model.commands)}\ndata: ".encode() + payload + b"\n\n")
                if not ingested.wait(2):
                    raise AssertionError("live TCP echo watchdog")
                self.reply(reply.body)
            def reply(self, body):
                raw = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
        class Server(ThreadingHTTPServer):
            daemon_threads = False
            def get_request(self):
                raw, address = super().get_request()
                raw.settimeout(3)
                try:
                    return tls._server_context.wrap_socket(raw, server_side=True), address
                except Exception:
                    raw.close()
                    raise
            def handle_error(self, *args):
                errors.append("synthetic peer failed")
        try:
            server = Server(("127.0.0.1", 0), Handler)
        except OSError as error:
            if error.errno == errno.EPERM:
                self.skipTest("loopback TCP bind denied by sandbox (EPERM)")
            raise
        self.assertEqual(server.server_address[0], "127.0.0.1")
        worker = threading.Thread(target=lambda: server.serve_forever(poll_interval=.05))
        worker.start()
        def close_server():
            events.put(None)
            server.shutdown()
            server.server_close()
            worker.join(3)
            self.assertFalse(worker.is_alive())
        self.addCleanup(close_server)
        directory = tempfile.TemporaryDirectory(prefix="hue-loopback-echo-")
        self.addCleanup(directory.cleanup)
        transport = HueHTTPS(f"https://127.0.0.1:{server.server_address[1]}", bridge_id=tls.bridge_id,
            bridge_mac=tls.bridge_mac, context=tls.context,
            load_credentials=lambda: dict(application_key="synthetic-test-only", client_key="00" * 16))
        bridge = HueBridge(transport, recovery=HueRecoveryJournal(directory.name))
        self.addCleanup(bridge.close)
        adapter = HueAdapter(AdapterConfig("area", "hue"), bridge=bridge, binding=model.binding)
        _call(adapter, 'refresh', "health")
        _call(adapter, 'refresh', "layout")
        original = bridge.ingest_event
        def ingest(*args):
            try:
                original(*args)
            finally:
                ingested.set()
        with patch.object(bridge, "ingest_event", side_effect=ingest):
            pump = threading.Thread(target=lambda: bridge.pump_events(limit=3))
            pump.start()
            try:
                self.assertTrue(connected.wait(2), "SSE connection watchdog")
                _call(adapter, 'set_power', False)
            finally:
                events.put(None)
                pump.join(3)
            self.assertFalse(pump.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual([c.element for c in model.commands], [0, 1, 2])
        self.assertEqual(last_result(adapter).outcome, "accepted")
        self.assertTrue(bridge._events_healthy)


if __name__ == "__main__":
    unittest.main()
