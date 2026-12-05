"""A9 recovery epochs and production TLS closes; synthetic, isolated peers only."""

from copy import deepcopy
from contextlib import ExitStack
import errno
import http.client
import io
import json
import socket
import ssl
import struct
import threading
import unittest
from unittest.mock import patch

from service.adapters.base import AdapterConfig, AdapterError
from service.adapters.hue import HueAdapter, HueBridge, HueHTTPS, HueRecoveryJournal
from service.house import House, Playback
from fakes.hue_bridge_fake import HueTLSFake, resource_id
from test_adapter_hue import frame_for
from fakes.hue_calls import call as _call
from test_adapter_interface import ErrorAssertions
import test_adapter_hue_recovery as recovery


class HueA9Tests(ErrorAssertions, unittest.TestCase):
    setUp = recovery.HueRecoveryTests.setUp
    tearDown = recovery.HueRecoveryTests.tearDown
    complete = recovery.HueRecoveryTests.complete

    def monitored(self, *, ct=370, brightness=200, observe_intent=True):
        self.transport.finish.clear()
        self.transport.entered.clear()
        self.transport.abort = False
        self.assertRefused("ambiguous-command", lambda: _call(self.adapter, 'set_power',
            True, colour={"ct": ct}, brightness=brightness))
        self.complete(abort=True)
        end = max(self.adapter._settled_at.values()) + self.adapter.RELAXATION_WINDOW
        if self.adapter._backoff_started is not None:
            end = max(end, self.adapter._backoff_started + self.adapter._relaxation_window())
        self.model.clock.advance(max(0, end - self.model.clock().mono))
        _call(self.adapter, 'reconcile')
        self.assertFalse(self.adapter.observe().ambiguous)
        self.transport.abort = False
        _call(self.adapter, 'set_power', False)
        if observe_intent:
            _call(self.adapter, 'reconcile')
        return dict(on={"on": True}, dimming={"brightness": round(brightness / 254 * 100, 4)},
                    color_temperature={"mirek": ct})

    def suspect(self, state):
        self.model.resources["light"][0].update(deepcopy(state))
        with self.assertLogs("service.adapters.hue", level="WARNING") as logs:
            _call(self.adapter, 'reconcile')
        self.assertEqual(len(logs.output), 1)
        self.assertEqual(logs.records[0].getMessage(),
                         f"hue-suspected-late-write light=area k={self.adapter._suspicion_k}")
        self.assertTrue(self.adapter.observe().ambiguous)

    def clear_window(self, duration):
        end = self.adapter._backoff_started + duration
        self.model.clock.advance(max(0, end - self.model.clock().mono - 1))
        _call(self.adapter, 'reconcile')
        self.assertTrue(self.adapter.observe().ambiguous)
        self.model.clock.advance(max(0, end - self.model.clock().mono))
        _call(self.adapter, 'reconcile')
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_repeated_recovery_doubles_then_caps_and_never_replays(self):
        for k, window in enumerate((10, 20, 40, 80, 160, 320, 600, 600, 600), 1):
            with self.subTest(k=k):
                state = self.monitored()
                commands = len(self.model.commands)
                self.suspect(state)
                epoch = self.adapter._quarantine_epoch
                _call(self.adapter, 'reconcile')  # the triggering observation is now the baseline
                self.assertEqual((self.adapter._suspicion_k, self.adapter._quarantine_epoch), (k, epoch))
                self.clear_window(window)
                self.assertEqual(len(self.model.commands), commands)
                _call(self.adapter, 'reconcile')
                self.assertEqual(self.adapter._suspicion_k, k)
                saved = self.journal.load(self.adapter._recovery_key)
                self.assertEqual(saved["backoff"]["k"], k)
                self.assertNotIn("disabled", saved)

    def test_same_cleared_command_can_raise_only_one_suspicion(self):
        state = self.monitored()
        self.suspect(state)
        self.clear_window(10)
        _call(self.adapter, 'set_power', False)
        _call(self.adapter, 'reconcile')
        self.model.resources["light"][0].update(state)
        _call(self.adapter, 'reconcile')
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertEqual(self.adapter._suspicion_k, 1)

    def test_unrelated_field_change_is_not_a_transition_into_the_old_command(self):
        state = self.monitored(observe_intent=False)
        self.model.resources["light"][0].update(state)
        self.model.resources["light"][0]["color"] = dict(xy=dict(x=.4, y=.4))
        _call(self.adapter, 'reconcile')
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertEqual(self.adapter._suspicion_k, 0)

    def test_missing_command_field_cannot_replace_the_qualifying_baseline(self):
        state = self.monitored(observe_intent=False)
        light = self.model.resources["light"][0]
        light.update(state)
        ct = light.pop("color_temperature")
        _call(self.adapter, 'reconcile')
        light["color_temperature"] = ct
        _call(self.adapter, 'reconcile')
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertEqual(self.adapter._suspicion_k, 0)

    def test_s_above_cap_is_never_shortened(self):
        state = self.monitored()
        self.adapter.RELAXATION_WINDOW = 900
        self.suspect(state)
        self.assertEqual(self.adapter._relaxation_window(), 900)
        self.clear_window(900)

    def test_second_suspicion_supersedes_running_window_and_stale_clearance(self):
        first = self.monitored(ct=370)
        second = self.monitored(ct=400)
        self.suspect(first)
        old_epoch = self.adapter._quarantine_epoch
        old_quarantine = self.adapter._quarantine
        old_serial = self.adapter._write_serial
        self.model.clock.advance(10)
        # A qualifying observation for the first epoch races a new transition
        # matching a different cleared command inside that very observation.
        self.suspect(second)
        self.assertEqual(self.adapter._suspicion_k, 2)
        self.assertGreater(self.adapter._quarantine_epoch, old_epoch)
        self.assertEqual(self.adapter.recovery_record["result"], "suspected late-write violation")
        lights = {light["id"]: deepcopy(light) for light in self.model.resources["light"]}
        self.adapter._record_support(lights, reconciliation=(
            old_quarantine, old_serial, "relaxation", self.bridge._guard_epoch))
        self.assertTrue(self.adapter.observe().ambiguous)
        self.clear_window(20)

    def test_suspicion_inside_window_moves_its_origin(self):
        first = self.monitored(ct=370)
        second = self.monitored(ct=400)
        self.suspect(first)
        old_start = self.adapter._backoff_started
        self.model.clock.advance(1)
        self.suspect(second)
        self.assertGreater(self.adapter._backoff_started, old_start)
        self.assertEqual(self.adapter._suspicion_k, 2)
        self.clear_window(20)

    def test_restart_retains_count_time_epoch_and_triggering_baseline(self):
        self.suspect(self.monitored())
        old_epoch, last = self.adapter._quarantine_epoch, self.adapter._last_suspicion_wall
        self.bridge.close()
        self.model.clock.mono = 0
        self.journal = HueRecoveryJournal(self.directory.name)
        self.bridge = HueBridge(self.transport, clock=self.model.clock, wait=self.model.clock.advance,
                                recovery=self.journal)
        self.adapter = HueAdapter(AdapterConfig("area", "hue"), bridge=self.bridge, binding=self.model.binding)
        _call(self.adapter, 'reconcile')
        self.assertEqual(self.adapter._suspicion_k, 1)
        self.assertEqual(self.adapter._last_suspicion_wall, last)
        self.assertGreaterEqual(self.adapter._quarantine_epoch, old_epoch)
        self.assertTrue(self.adapter.observe().ambiguous)
        self.clear_window(10)
        self.assertEqual(self.adapter._suspicion_k, 1)

    def test_restart_after_clearance_retains_consumption_and_backoff(self):
        state = self.monitored()
        self.suspect(state)
        self.clear_window(10)
        last = self.adapter._last_suspicion_wall
        self.bridge.close()
        self.model.clock.mono = 0
        self.journal = HueRecoveryJournal(self.directory.name)
        self.bridge = HueBridge(self.transport, clock=self.model.clock, wait=self.model.clock.advance,
                                recovery=self.journal)
        self.adapter = HueAdapter(AdapterConfig("area", "hue"), bridge=self.bridge, binding=self.model.binding)
        _call(self.adapter, 'reconcile')
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertEqual(self.adapter._last_suspicion_wall, last)
        self.assertEqual(self.adapter._suspicion_k, 1)
        _call(self.adapter, 'set_power', False)
        _call(self.adapter, 'reconcile')
        self.model.resources["light"][0].update(state)
        _call(self.adapter, 'reconcile')
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertEqual(self.adapter._suspicion_k, 1)

    def test_count_resets_after_twenty_four_hours_of_monotonic_quiet(self):
        self.suspect(self.monitored())
        self.clear_window(10)
        started = self.adapter._last_suspicion_mono
        self.model.clock.wall += 7 * 86400  # a wall-clock jump cannot reset it
        _call(self.adapter, 'reconcile')
        self.assertEqual(self.adapter._suspicion_k, 1)
        self.model.clock.advance(86400 - (self.model.clock().mono - started))
        _call(self.adapter, 'reconcile')
        self.assertEqual(self.adapter._suspicion_k, 0)
        saved = self.journal.load(self.adapter._recovery_key)
        self.assertEqual(saved["backoff"], dict(k=0, last_suspicion=None))
        self.suspect(self.monitored())
        self.assertEqual(self.adapter._suspicion_k, 1)

    def test_journal_failure_does_not_erase_the_foreign_end_notification(self):
        state = self.monitored()
        outcomes = []
        self.adapter._on_cancel = outcomes.append
        with patch.object(self.journal, "save", side_effect=OSError()):
            self.suspect(state)
        self.assertEqual([outcome.end_reason for outcome in outcomes], ["foreign"])
        self.assertTrue(self.adapter.observe().ambiguous)
        self.assertTrue(self.adapter._recovery_bad)

    def test_running_area_ends_foreign_none_and_new_start_works_after_clearance(self):
        state = self.monitored()
        self.bridge._stream = self.model  # the reviewed synthetic claim/DTLS sink
        _call(self.adapter, 'apply_colours', frame_for(self.adapter), start=True)
        playback = Playback(dict(round=100, end="off"), running=True, generation=1)
        # Wire the production cancellation callback to the existing house end
        # hook. This exercises controller last_end without introducing an engine.
        house = House.__new__(House)
        house.lock, house.clock = threading.RLock(), self.model.clock
        house.playbacks, house.members = {"area": playback}, {"area": ("running", None, 1)}
        house.intents = []
        callbacks = []
        def cancelled(outcome):
            callbacks.append((outcome.end_reason, self.bridge._lock._is_owned()))
            if outcome.end_reason == "foreign":
                house.ended("area", playback.generation, outcome.end_reason)
        self.adapter._on_cancel = cancelled
        commands = len(self.model.commands)
        self.suspect(state)
        self.assertEqual(callbacks, [("foreign", False)])
        self.assertFalse(playback.running)
        self.assertEqual({k: playback.last_end[k] for k in ("reason", "look")},
                         dict(reason="foreign", look="none"))
        self.assertEqual(house.intents, [])
        self.clear_window(10)
        self.assertEqual(len(self.model.commands), commands)
        self.assertIsNone(self.adapter.read_frame()["frame"])
        _call(self.adapter, 'apply_colours', frame_for(self.adapter), start=True)
        self.assertIsNotNone(self.adapter.read_frame()["frame"])


class HueTLSCloseTests(unittest.TestCase):
    def test_abort_cannot_be_undone_by_eof_partial_body_valid_body_or_read_error(self):
        replies = {
            "eof": b"HTTP/1.1 200 OK\r\n\r\n",
            "partial": b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n{",
            "valid": b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}",
            "error": b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}",
        }
        for result, raw in replies.items():
            with self.subTest(read_result=result):
                class Socket:
                    closed = False
                    def __init__(self):
                        self.options = [struct.pack("ii", 1, 0)]
                    def settimeout(self, value):
                        pass
                    def sendall(self, value):
                        pass
                    def makefile(self, mode):
                        return io.BytesIO(raw)
                    def setsockopt(self, level, option, value):
                        self.options.append(value)
                    def getsockopt(self, *args):
                        return self.options[-1]
                    def close(self):
                        self.closed = True
                    def fileno(self):
                        return -1 if self.closed else 99
                transport = HueHTTPS(bridge_id=HueTLSFake.bridge_id, bridge_mac=HueTLSFake.bridge_mac,
                                    load_credentials=lambda: dict(application_key="synthetic-test-only", client_key="00" * 16))
                connection, wire = transport._connection(2), Socket()
                connection.response_class = http.client.HTTPResponse
                connection.sock = connection.opened_socket = wire
                connection.abortive = True
                connection.connect = lambda: None
                getresponse, responses, read_results = connection.getresponse, [], []
                def aborted_response():
                    response = getresponse()
                    responses.append(response)
                    # Model a pending read awakened by abort, including Linux's
                    # EOF result, without depending on the host's socket API.
                    connection._request_abort()
                    read = response.read
                    def read_after_abort(limit):
                        if result == "error":
                            read_results.append("error")
                            raise ConnectionResetError()
                        data = read(limit)
                        read_results.append(data)
                        return data
                    response.read = read_after_abort
                    return response
                connection.getresponse = aborted_response
                transport._connection = lambda timeout: connection
                with self.assertRaises(AdapterError) as raised:
                    transport.request("PUT", "/clip/v2/resource/light/" + resource_id(200), {"on": {"on": False}})
                self.assertEqual(raised.exception.word, "ambiguous-command")
                self.assertEqual(read_results, [{"eof": b"", "partial": b"{", "valid": b"{}", "error": "error"}[result]])
                self.assertTrue(transport._exchange.done.is_set())
                self.assertIsNone(transport._exchange.reply)
                self.assertEqual(wire.options, [struct.pack("ii", 1, 0)])
                self.assertTrue(transport._exchange.closed)
                self.assertTrue(responses[0].isclosed())
                self.assertEqual(wire.fileno(), -1)

    def test_eof_before_declared_body_length_retains_abortive_linger(self):
        # HTTPResponse.isclosed() is true even after an empty, truncated body.
        # Parse a real HTTP response so that this does not mistake file closure
        # for successful HTTP framing.
        class Socket:
            closed = False
            options = [struct.pack("ii", 1, 0)]
            def settimeout(self, value):
                pass
            def sendall(self, value):
                pass
            def makefile(self, mode):
                return io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n")
            def setsockopt(self, level, option, value):
                self.options.append(value)
            def getsockopt(self, *args):
                return self.options[-1]
            def close(self):
                self.closed = True
            def fileno(self):
                return -1 if self.closed else 99
        transport = HueHTTPS(bridge_id=HueTLSFake.bridge_id, bridge_mac=HueTLSFake.bridge_mac,
                            load_credentials=lambda: dict(application_key="synthetic-test-only", client_key="00" * 16))
        connection, wire = transport._connection(2), Socket()
        connection.response_class = http.client.HTTPResponse
        connection.sock = connection.opened_socket = wire
        connection.abortive = True
        connection.connect = lambda: None
        transport._connection = lambda timeout: connection
        reply = transport.request("PUT", "/clip/v2/resource/light/" + resource_id(200), {"on": {"on": False}})
        self.assertIsNone(reply.body)
        self.assertEqual(wire.options, [struct.pack("ii", 1, 0)])
        self.assertTrue(transport._exchange.closed)

    def exchange(self, *, abort, connection_close=False, ipc=False, abort_after_completion=False):
        tls = HueTLSFake().__enter__()
        self.addCleanup(tls.__exit__, None, None, None)
        if ipc:
            client, peer_socket = socket.socketpair()
            self.addCleanup(client.close)
            self.addCleanup(peer_socket.close)
            port = 443
        else:
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.addCleanup(listener.close)
            try:
                listener.bind(("127.0.0.1", 0))
            except OSError as error:
                if error.errno == errno.EPERM:
                    self.skipTest("loopback TCP bind denied by sandbox (EPERM)")
                raise
            listener.listen(1)
            listener.settimeout(3)
            port = listener.getsockname()[1]
        arrived, release = threading.Event(), threading.Event()
        now, peer_result, request_result, connections, linger = [0], [], [], [], []
        def serve():
            try:
                raw = peer_socket if ipc else listener.accept()[0]
                with raw, tls._server_context.wrap_socket(raw, server_side=True) as peer:
                    peer.settimeout(3)
                    data = b""
                    while b"\r\n\r\n" not in data:
                        part = peer.recv(4096)
                        if not part:
                            raise AssertionError("synthetic request missing headers")
                        data += part
                    headers, body = data.split(b"\r\n\r\n", 1)
                    length = next(int(line.split(b":", 1)[1]) for line in headers.split(b"\r\n")
                                  if line.lower().startswith(b"content-length:"))
                    while len(body) < length:
                        part = peer.recv(4096)
                        if not part:
                            raise AssertionError("synthetic request missing body")
                        body += part
                    arrived.set()
                    if not release.wait(3):
                        raise AssertionError("synthetic peer release watchdog")
                    if abort:
                        # The worker's next read observes that D has passed;
                        # the response is deliberately incomplete.
                        try:
                            peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n{")
                        except (BrokenPipeError, ConnectionResetError):
                            # The client's RST can arrive before this write.
                            # Either error proves an abort, never close_notify.
                            peer_result.append("reset")
                            return
                    else:
                        payload = json.dumps(dict(errors=[], data=[dict(rid=resource_id(200), rtype="light")])).encode()
                        close = b"Connection: close\r\n" if connection_close else b""
                        peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(payload)).encode()
                                     + b"\r\n" + close + b"\r\n" + payload)
                    try:
                        # TLS can map an abrupt transport EOF to b"". Observe
                        # the TCP reset directly, with no post-abort TLS bytes.
                        data = socket.socket.recv(peer, 1) if abort else peer.recv(1)
                        peer_result.append("graceful" if data == b"" else "unexpected-data")
                    except ConnectionResetError:
                        peer_result.append("reset")
            except ConnectionResetError:
                peer_result.append("reset")
                arrived.set()
            except Exception as error:
                peer_result.append(type(error).__name__)
                arrived.set()
        transport = HueHTTPS(f"https://127.0.0.1:{port}", bridge_id=tls.bridge_id,
                            bridge_mac=tls.bridge_mac, context=tls.context,
                            load_credentials=lambda: dict(application_key="synthetic-test-only", client_key="00" * 16))
        create = transport._connection
        def connection(timeout):
            result = create(timeout)
            close = result.close
            def closing():
                opened = result.opened_socket
                if opened is not None and opened.fileno() != -1:
                    linger.append(opened.getsockopt(socket.SOL_SOCKET, socket.SO_LINGER, 8))
                close()
            result.close = closing
            connections.append(result)
            return result
        transport._connection = connection
        if abort_after_completion:
            close = transport._close_connection
            def abort_then_close(connection, response, socket_guard, completed):
                connection._request_abort()
                return close(connection, response, socket_guard, completed)
            transport._close_connection = abort_then_close
        def request():
            try:
                reply = transport.request("PUT", "/clip/v2/resource/light/" + resource_id(200),
                                          {"on": {"on": False}}, drain_deadline=33)
                request_result.append(reply.status)
            except AdapterError as error:
                request_result.append(error.word)
        server, caller = threading.Thread(target=serve), threading.Thread(target=request)
        with ExitStack() as stack:
            stack.enter_context(patch("service.adapters.hue.time.monotonic", side_effect=lambda: now[0]))
            if ipc:
                stack.enter_context(patch("service.adapters.hue.http.client.HTTPConnection.connect",
                                          lambda c: setattr(c, "sock", client)))
            server.start()
            caller.start()
            try:
                self.assertTrue(arrived.wait(3), "synthetic TLS request watchdog")
                if abort:
                    now[0] = 33
            finally:
                release.set()
                caller.join(3)
                if transport._exchange is not None:
                    self.assertTrue(transport._exchange.done.wait(3), "synthetic TLS worker close watchdog")
                server.join(3)
        self.assertFalse(server.is_alive() or caller.is_alive())
        self.assertEqual(request_result, ["ambiguous-command"] if abort else [200])
        self.assertEqual(peer_result, ["reset"] if abort else ["graceful"])
        # Connection: close detaches the socket before its response is consumed;
        # that early detach is not a physical close while the file wrapper lives.
        self.assertEqual(linger[-1], struct.pack("ii", 1 if abort else 0, 0))
        self.assertTrue(transport._exchange.closed)
        self.assertTrue(connections[0].response_wrapper.isclosed())
        self.assertEqual(connections[0].opened_socket.fileno(), -1)

    def test_completed_tls_exchange_closes_gracefully(self):
        self.exchange(abort=False)

    def test_completed_connection_close_tls_exchange_closes_gracefully(self):
        self.exchange(abort=False, connection_close=True)

    def test_aborted_tls_exchange_sends_reset_and_closes_wrappers(self):
        self.exchange(abort=True)

    def test_aborted_tls_peer_write_reset_is_counted_as_reset_over_local_ipc(self):
        sendall = ssl.SSLSocket.sendall
        for error in (BrokenPipeError, ConnectionResetError):
            with self.subTest(peer_write_error=error.__name__):
                writes = []
                def peer_sendall(peer, data, *args, **kwargs):
                    if data.startswith(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n"):
                        writes.append(error.__name__)
                        raise error()
                    return sendall(peer, data, *args, **kwargs)
                with patch.object(ssl.SSLSocket, "sendall", peer_sendall):
                    self.exchange(abort=True, ipc=True)
                self.assertEqual(writes, [error.__name__])

    def test_completed_tls_exchange_closes_gracefully_over_local_ipc(self):
        self.exchange(abort=False, ipc=True)

    def test_completed_connection_close_retains_descriptor_until_linger_change_over_local_ipc(self):
        self.exchange(abort=False, connection_close=True, ipc=True)

    def test_validated_response_before_abort_keeps_graceful_close_over_local_ipc(self):
        self.exchange(abort=False, ipc=True, abort_after_completion=True)


if __name__ == "__main__":
    unittest.main()
