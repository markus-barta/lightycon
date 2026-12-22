"""Idle SSE/REST guard races; synthetic bridge, clock and wire only."""

from dataclasses import asdict
import json
import unittest
from unittest.mock import patch

from service.adapters import hue
from fakes.hue_bridge_fake import HueBridgeFake, HueTLSFake, make_hue
from fakes.hue_calls import call
from test_adapter_hue import frame_for
from test_hue_binding_readout import HueFixture


class HueGuardLivenessTests(HueFixture, unittest.TestCase):
    def bound(self):
        self.row["options"]["binding"] = json.loads(json.dumps(asdict(self.model.binding)))
        runtime = self.runtime()
        adapter = self.pair(runtime)
        self.assertIsNone(adapter.refresh("health", context=self.context()).error)
        self.assertIsNone(adapter.refresh("layout", context=self.context()).error)
        return runtime, adapter, adapter.bridge

    def test_idle_disconnect_races_at_minute_multiples_do_not_drop_guard(self):
        runtime, adapter, bridge = self.bound()
        job = next(iter(runtime.hue_jobs.values()))
        # Model only the supplied cadence, not a claim about bridge firmware.
        # EOF/idle timeout calls event_lost on the event worker while a GET is
        # in flight. Its epoch invalidation is injected at the same boundary.
        intervals = (120, 121, 181, 241, 301, 422, 482, 602)
        lapses, elapsed = [], 0
        for interval in intervals:
            elapsed += interval
            lapses.append(elapsed)
        start = self.clock().mono
        failures, lost_at = [], []
        for second in range(1, lapses[-1] + 1):
            self.clock.advance(start + second - self.clock().mono)
            surface = ("hue-guard", "health", "current")[len(lost_at) % 3]
            def after_request(method, path):
                if second in lapses and path.endswith("/entertainment_configuration"):
                    self.model.after_request = None  # one disconnect, then healthy REST
                    lost_at.append(second)
                    bridge.event_lost()
            self.model.after_request = after_request
            if second in lapses and surface != "hue-guard":
                error = adapter.refresh(surface, context=self.context()).error
            else:
                try:
                    job.guard(self.context())
                    error = None
                except hue.AdapterError as failure:
                    error = failure.word
            if error or not adapter.observe().guard_known:
                failures.append((second, surface, error, adapter.observe().guard_known))
        self.assertEqual(lost_at, lapses)
        self.assertEqual(failures, [])
        self.assertFalse(bridge._events_healthy)  # REST success does not invent SSE health
        self.assertEqual(self.model.commands, [])
        self.assertEqual(self.model.frames, [])

    def test_retry_observes_foreign_owner_instead_of_committing_old_idle_reply(self):
        _, adapter, bridge = self.bound()
        frame = frame_for(adapter)
        def takeover(method, path):
            if path.endswith("/entertainment_configuration"):
                self.model.after_request = None
                self.model.external()
                bridge.event_lost()
        self.model.after_request = takeover
        bridge._read_areas(self.context().deadline)
        self.assertEqual(bridge._guard(adapter, self.clock()), (True, True))
        self.assertEqual(adapter.apply_colours(frame, context=self.context(), start=True).error, "syncing")
        self.assertEqual(adapter.set_power(False, context=self.context()).error, "syncing")
        self.assertFalse(any(c.kind in ("claim", "stream", "release") for c in self.model.calls))
        self.assertEqual(self.model.commands, [])

    def test_repeated_epoch_loss_stays_unknown_and_never_writes(self):
        _, adapter, bridge = self.bound()
        frame = frame_for(adapter)
        def lose(method, path):
            if path.endswith("/entertainment_configuration"):
                bridge.event_lost()
        self.model.after_request = lose
        before = len(self.model.calls)
        with self.assertRaises(hue.AdapterError) as failure:
            bridge._read_areas(self.context().deadline)
        self.assertEqual(failure.exception.word, "sync-unknown")
        self.assertEqual(len(self.model.calls) - before, 2)
        self.assertFalse(adapter.observe().guard_known)
        self.assertEqual(adapter.set_power(False, context=self.context()).error, "sync-unknown")
        self.assertEqual(adapter.apply_colours(frame, context=self.context(), start=True).error, "sync-unknown")
        self.assertFalse(any(c.kind in ("claim", "stream", "release") for c in self.model.calls))
        self.assertEqual(self.model.commands, [])
        self.assertEqual(self.model.frames, [])

    def test_event_loss_cancels_command_then_fresh_read_allows_new_light_command(self):
        _, adapter, bridge = self.bound()
        def lose_once(method, path):
            if path.endswith("/entertainment_configuration"):
                self.model.after_request = None
                bridge.event_lost()
        self.model.after_request = lose_once
        before_calls = len(self.model.calls)
        with self.assertLogs(hue.__name__, level="WARNING") as logs:
            self.assertEqual(adapter.set_power(False, context=self.context()).error, "sync-unknown")
        self.assertEqual(len(self.model.calls) - before_calls, 1)
        self.assertTrue(any("reason=fence-cancelled" in line for line in logs.output))
        self.assertEqual(self.model.commands, [])
        before = self.clock().mono
        bridge._read_areas(self.context().deadline)
        self.assertLess(self.clock().mono - before, 1)
        self.assertIsNone(adapter.set_power(False, context=self.context()).error)
        self.assertEqual(len(self.model.commands), len(adapter.binding.elements))
        self.assertEqual(self.model.frames, [])

    def test_retry_uses_original_deadline_and_rest_slot(self):
        _, adapter, bridge = self.bound()
        self.clock.advance(1)  # first GET has a free slot
        def lose(method, path):
            if path.endswith("/entertainment_configuration"):
                bridge.event_lost()
        self.model.after_request = lose
        before, started = len(self.model.calls), self.clock().mono
        with self.assertLogs(hue.__name__, level="WARNING") as logs:
            with self.assertRaises(hue.AdapterError) as failure:
                bridge._read_areas(started + .1)
        self.assertEqual(failure.exception.word, "deadline-exceeded")
        self.assertEqual(len(self.model.calls) - before, 1)  # retry cannot fit 1/8 s slot
        self.assertEqual(self.clock().mono, started)
        self.assertFalse(adapter.observe().guard_known)
        self.assertTrue(any("reason=read-failed:deadline-exceeded" in line for line in logs.output))

    def test_area_read_failures_report_adapter_words_without_retry(self):
        _, _, bridge = self.bound()
        for word in ("device-unreachable", "sync-unknown", "deadline-exceeded"):
            with self.subTest(word=word):
                with patch.object(bridge, "_read", side_effect=hue.AdapterError(word)) as read:
                    with self.assertLogs(hue.__name__, level="WARNING") as logs:
                        with self.assertRaises(hue.AdapterError) as failure:
                            bridge._read_areas(self.context().deadline)
                self.assertEqual(failure.exception.word, word)
                read.assert_called_once()
                self.assertEqual(len(logs.output), 1)
                self.assertIn("reason=read-failed:" + word, logs.output[0])

    def test_epoch_collision_with_cancelled_fence_does_not_retry(self):
        _, _, bridge = self.bound()
        with patch.object(bridge, "_read_areas_once", side_effect=hue._GuardEpochChanged("sync-unknown")) as read:
            with self.assertLogs(hue.__name__, level="WARNING") as logs:
                with self.assertRaises(hue.AdapterError) as failure:
                    bridge._read_areas(self.context().deadline, fence=lambda: False)
        self.assertEqual(failure.exception.word, "sync-unknown")
        read.assert_called_once()
        self.assertEqual(len(logs.output), 1)
        self.assertIn("reason=fence-cancelled", logs.output[0])

    def test_event_invalidations_log_specific_reasons_after_unlock(self):
        _, adapter, bridge = self.bound()
        cases = (
            ("events-malformed", "malformed", {}),
            ("events-replayed", "repeated", []),
            ("area-unknown", "unknown", [dict(type="update", data=[dict(
                type="entertainment_configuration", id="00000000-0000-0000-0000-000000000999")])]),
            ("events-malformed", "deleted", [dict(type="delete", data=[dict(
                type="entertainment_configuration", id=adapter.binding.area)])]),
        )
        for reason, event_id, envelope in cases:
            with self.subTest(reason=reason, event_id=event_id):
                self.clock.advance(61)
                bridge._read_areas(self.context().deadline)
                bridge.ingest_event("repeated", [])
                epoch, generation = bridge._guard_epoch, adapter._generation
                warnings = []
                def warning(message, *args):
                    warnings.append((bridge._lock._is_owned(), message % args))
                with patch.object(hue.logging.getLogger(hue.__name__), "warning", side_effect=warning):
                    bridge.ingest_event(event_id, envelope)
                self.assertEqual(warnings, [(False, "hue-guard-lapse reason=" + reason)])
                self.assertIsNone(bridge._guard_at)
                self.assertGreater(bridge._guard_epoch, epoch)
                self.assertGreater(adapter._generation, generation)
                self.assertFalse(bridge._events_healthy)

    def test_pump_transport_loss_reasons_and_adapter_words(self):
        _, _, bridge = self.bound()
        cases = ((StopIteration(), "events-eof"), (TimeoutError(), "events-idle"),
                 (hue.AdapterError("device-unreachable"), "read-failed:device-unreachable"),
                 (hue.AdapterError("sync-unknown"), "read-failed:sync-unknown"),
                 (hue.AdapterError("deadline-exceeded"), "read-failed:deadline-exceeded"))
        for error, reason in cases:
            with self.subTest(reason=reason):
                with patch.object(bridge._transport, "events", side_effect=error):
                    with patch.object(bridge, "_read_areas", side_effect=hue.AdapterError("device-unreachable")):
                        with self.assertLogs(hue.__name__, level="WARNING") as logs:
                            bridge.pump_events(limit=1)
                self.assertEqual(len(logs.output), 1)
                self.assertIn("reason=" + reason, logs.output[0])

    def pump_lost(self, bridge, reason):
        """One pump whose stream ends with this transport reason; the log records."""
        with patch.object(bridge._transport, "events", side_effect=hue._EventStreamError(reason)):
            with self.assertLogs(hue.__name__, level="INFO") as logs:
                bridge.pump_events(limit=1)
        return [(record.levelname, record.getMessage()) for record in logs.records]

    def test_quiet_bridge_idle_reconnect_that_recovers_is_information_only(self):
        # OPS-1023: about 28 of these an hour are normal on a quiet bridge.
        _, adapter, bridge = self.bound()
        for _ in range(28):
            self.clock.advance(125)
            epoch, generation = bridge._guard_epoch, adapter._generation
            self.assertEqual(self.pump_lost(bridge, "events-idle"),
                             [("INFO", "hue-guard-lapse reason=events-idle recovered")])
            # Only the log level is new: the loss still cancels and invalidates.
            self.assertGreater(adapter._generation, generation)
            self.assertGreater(bridge._guard_epoch, epoch + 1)  # loss, then the read
            self.assertFalse(bridge._events_healthy)
            self.assertTrue(adapter.observe().guard_known)

    def test_idle_end_of_a_bridge_that_does_not_answer_still_warns(self):
        _, adapter, bridge = self.bound()
        # Right after a recovered one: information never uses up the warning.
        self.assertEqual([level for level, _ in self.pump_lost(bridge, "events-idle")], ["INFO"])
        with patch.object(bridge._transport, "request", side_effect=hue.AdapterError("device-unreachable")):
            self.clock.advance(1)
            self.assertEqual(self.pump_lost(bridge, "events-idle"), [
                ("WARNING", "hue-guard-lapse reason=read-failed:device-unreachable"),
                ("WARNING", "hue-guard-lapse reason=events-idle")])
        self.assertFalse(adapter.observe().guard_known)

    def test_idle_end_that_cost_us_or_met_somebody_else_still_warns(self):
        # OPS-1023: the area read answers in every case. That alone is no proof
        # that nothing was lost.
        def play(adapter, model, bridge):
            call(adapter, "apply_colours", frame_for(adapter))
            self.assertIs(bridge._leases[model.binding.area], adapter)
        def stop(adapter, model, bridge):
            play(adapter, model, bridge)
            call(adapter, "set_power", False)
        def unknown_owner(adapter, model, bridge):
            model.area()["status"] = "synthetic-new-status"
        cases = (
            ("quiet", (), "INFO"),
            ("stopped before", (stop,), "INFO"),
            ("programme interrupted", (play,), "WARNING"),
            ("programme interrupted and area taken over", (play, lambda a, model, b: model.external()), "WARNING"),
            ("area taken over", (lambda a, model, b: model.external(),), "WARNING"),
            ("overlapping area taken over", (lambda a, model, b: model.external(2),), "WARNING"),
            ("owner unknown", (unknown_owner,), "WARNING"),
            ("command waiting", (lambda adapter, m, b: adapter._control_lock.acquire(),), "WARNING"),
        )
        for name, before, level in cases:
            with self.subTest(case=name):
                adapter, model, bridge = make_hue()
                call(adapter, "refresh", "health")
                call(adapter, "refresh", "layout")
                for step in before:
                    step(adapter, model, bridge)
                model.clock.advance(5)
                def idle(**kwargs):
                    raise hue._EventStreamError("events-idle")
                model.events.source = idle
                with self.assertLogs(hue.__name__, level="INFO") as logs:
                    bridge.pump_events(limit=1)
                self.assertEqual([(record.levelname, record.getMessage()) for record in logs.records],
                                 [(level, "hue-guard-lapse reason=events-idle" + " recovered" * (level == "INFO"))])
                if name == "programme interrupted":  # one loss, one warning
                    model.idle()
                    bridge._read_areas(model.clock().mono + 2)
                    model.clock.advance(125)
                    with self.assertLogs(hue.__name__, level="INFO") as logs:
                        bridge.pump_events(limit=1)
                    self.assertEqual([record.levelname for record in logs.records], ["INFO"])

    def test_every_other_stream_loss_warns_even_if_the_area_read_recovers(self):
        _, adapter, bridge = self.bound()
        for reason in ("events-eof", "events-malformed", "auth", "read-failed:TimeoutError",
                       "read-failed:device-unreachable"):
            with self.subTest(reason=reason):
                self.clock.advance(1)
                self.assertEqual(self.pump_lost(bridge, reason),
                                 [("WARNING", "hue-guard-lapse reason=" + reason)])
                self.assertTrue(adapter.observe().guard_known)

    def test_fence_cancelled_after_the_reply_is_not_logged_as_a_deadline(self):
        _, _, bridge = self.bound()
        read, state = bridge._read, []
        def cancelled_after_reply(*args, **kwargs):
            areas = read(*args, **kwargs)
            state.append("cancelled")
            return areas
        def fence():
            # The log word must not need the fence again after its refusal.
            self.assertNotIn("refused", state)
            if "cancelled" in state:
                state.append("refused")
                return False
            return True
        with patch.object(bridge, "_read", side_effect=cancelled_after_reply):
            with self.assertLogs(hue.__name__, level="WARNING") as logs:
                with self.assertRaises(hue.AdapterError) as failure:
                    bridge._read_areas(self.context().deadline, fence=fence)
        self.assertEqual(state, ["cancelled", "refused"])
        self.assertEqual(failure.exception.word, "deadline-exceeded")  # the caller's word is unchanged
        self.assertEqual([r.getMessage() for r in logs.records], ["hue-guard-lapse reason=fence-cancelled"])

    def test_missing_event_key_logs_auth_and_invalidates_guard(self):
        _, adapter, bridge = self.bound()
        epoch, generation = bridge._guard_epoch, adapter._generation
        with patch.object(bridge._transport, "_key", return_value=None):
            with patch.object(bridge._transport, "events") as events:
                with self.assertLogs(hue.__name__, level="WARNING") as logs:
                    bridge.pump_events(limit=1)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("reason=auth", logs.output[0])
        events.assert_not_called()
        self.assertIsNone(bridge._guard_at)
        self.assertGreater(bridge._guard_epoch, epoch)
        self.assertGreater(adapter._generation, generation)

    def test_diagnostic_clock_or_lock_failure_does_not_escape(self):
        _, _, bridge = self.bound()
        with patch.object(bridge, "clock", side_effect=RuntimeError("synthetic-clock-failure")):
            bridge._warn_lapse("events-stale")
        with patch.object(bridge, "_lock") as lock:
            lock.__enter__.side_effect = RuntimeError("synthetic-lock-failure")
            bridge._warn_lapse("events-stale")

    def test_lapse_diagnostics_are_value_free_and_limited_per_reason(self):
        _, adapter, bridge = self.bound()
        def broken(**kwargs):
            raise RuntimeError("synthetic-private-exception-value")
        self.model.events.source = broken
        # This runtime uses HueHTTPS; replace only its event wire with the fake.
        with patch.object(bridge._transport, "events", self.model.events):
            with self.assertLogs(hue.__name__, level="WARNING") as logs:
                bridge.pump_events(limit=1)
                bridge.pump_events(limit=1)
                self.model.unauthorized = True
                self.assertEqual(adapter.refresh("health", context=self.context()).error, "not-paired")
        self.assertEqual(sum("reason=read-failed:RuntimeError" in line for line in logs.output), 1)
        self.assertTrue(any("reason=auth" in line for line in logs.output))
        self.assertNotIn("synthetic-private-exception-value", str(logs.output))
        self.assertNotIn(self.model._synthetic_app, str(logs.output))

    def test_logging_failure_does_not_skip_cancellation_or_guard_recovery(self):
        _, adapter, bridge = self.bound()
        generation = adapter._generation
        with patch.object(hue.logging.getLogger(hue.__name__), "warning", side_effect=RuntimeError()):
            bridge.event_lost()
            self.assertGreater(adapter._generation, generation)
            bridge._read_areas(self.context().deadline)
        self.assertTrue(adapter.observe().guard_known)


class HueSSELivenessTests(unittest.TestCase):
    def transport(self, fake):
        fake.chunked, fake.content_type = True, "text/event-stream"
        return fake.attach(hue.HueHTTPS(fake.endpoint, context=fake.context,
            bridge_id=fake.bridge_id, bridge_mac=fake.bridge_mac,
            load_credentials=lambda: dict(application_key="synthetic-test-only", client_key="00" * 16)))

    def malformed_transport(self, fake, frame):
        # A following valid event must never hide the malformed frame.
        fake.payload = frame + b'\n\nid: later\ndata: [{"type":"update","data":[]}]\n\n'
        return self.transport(fake)

    def test_nonempty_malformed_data_fails_closed_in_transport(self):
        for frame in (b"data: {", b"data: [1,", b"data: not-json"):
            with self.subTest(frame=frame), HueTLSFake() as fake:
                transport = self.malformed_transport(fake, frame)
                with self.assertRaises(hue.AdapterError) as failure:
                    list(transport.events())
                self.assertEqual(failure.exception.word, "sync-unknown")
                self.assertEqual(failure.exception.reason, "events-malformed")

    def test_nonempty_malformed_data_fails_closed_through_pump(self):
        for frame in (b"data: {", b"data: [1,", b"data: not-json"):
            with self.subTest(frame=frame), HueTLSFake() as fake:
                bridge = hue.HueBridge(self.malformed_transport(fake, frame))
                try:
                    bridge._guard_at, bridge._events_healthy = 1, True
                    epoch = bridge._guard_epoch
                    with patch.object(bridge, "event_lost", wraps=bridge.event_lost) as lost:
                        with patch.object(bridge, "_read_areas", side_effect=hue.AdapterError("device-unreachable")) as read:
                            with self.assertLogs(hue.__name__, level="WARNING") as logs:
                                bridge.pump_events(limit=1)
                    lost.assert_called_once_with(reason="events-malformed")
                    read.assert_called_once()
                    self.assertIsNone(bridge._guard_at)
                    self.assertEqual(bridge._guard_epoch, epoch + 1)
                    self.assertFalse(bridge._events_healthy)
                    self.assertIsNone(bridge._event_reader)
                    self.assertIn("reason=events-malformed", logs.output[0])
                finally:
                    bridge.close()

    def test_whitespace_frame_next_to_real_event_is_applied_without_guard_renewal(self):
        model = HueBridgeFake()
        with HueTLSFake() as fake:
            update = dict(id=model.binding.area, type="entertainment_configuration", status="active")
            fake.payload = (b'data: \t \n\nid: real\ndata: ' +
                            json.dumps([dict(type="update", data=[update])]).encode() + b'\n\ndata: \t\n\n')
            bridge = hue.HueBridge(self.transport(fake), clock=model.clock)
            try:
                bridge._areas = {area["id"]: area for area in model.resources["entertainment_configuration"]}
                bridge._guard_at = model.clock().mono
                epoch, guard_at = bridge._guard_epoch, bridge._guard_at
                with patch.object(bridge, "event_lost", wraps=bridge.event_lost) as lost:
                    with patch.object(bridge, "_read_areas") as read:
                        bridge.pump_events(limit=1)
                lost.assert_not_called()
                read.assert_not_called()
                self.assertEqual(bridge._areas[model.binding.area]["status"], "active")
                self.assertEqual(bridge._guard_epoch, epoch + 1)
                self.assertEqual(bridge._guard_at, guard_at)
                self.assertTrue(bridge._events_healthy)
            finally:
                bridge.close()

    def test_transport_timeout_and_adapter_failures_keep_value_free_reasons(self):
        with HueTLSFake() as fake:
            transport = self.transport(fake)
            for error, reason in ((TimeoutError("synthetic-private-timeout"), "read-failed:TimeoutError"),
                                  (hue.AdapterError("device-unreachable"), "read-failed:device-unreachable")):
                with self.subTest(reason=reason):
                    with patch.object(transport, "_connection", side_effect=error):
                        with self.assertRaises(hue.AdapterError) as failure:
                            list(transport.events())
                    self.assertEqual(failure.exception.word, "sync-unknown")
                    self.assertEqual(failure.exception.reason, reason)

    def test_only_an_open_silent_stream_is_idle(self):
        read = hue._DeadlineReader._read1
        # The class name of a header timeout is http.client's cleanup error.
        for opened, reason in ((True, "events-idle"), (False, "read-failed:")):
            def silent(reader, size):
                if (reader._idle_timeout is not None) is opened:
                    raise TimeoutError()
                return read(reader, size)
            with self.subTest(opened=opened), HueTLSFake() as fake:
                transport = self.transport(fake)
                with patch.object(hue._DeadlineReader, "_read1", silent):
                    with self.assertRaises(hue.AdapterError) as failure:
                        list(transport.events())
                self.assertTrue(failure.exception.reason.startswith(reason), failure.exception.reason)

    def test_silence_within_an_event_is_a_lost_event_not_an_idle_stream(self):
        # OPS-1023: cut the stream after every single byte. It is idle only
        # where no event has begun; a comment is no event.
        lines = (b": hi\n\n", b"id: update-1\n", b'data: [{"type":"update","data":[]}]\n', b"\n", b": hi\n", b"event: x")
        chunks = [f"{len(line):x}\r\n".encode() + line for line in lines]
        wire, quiet = b"", {0}
        for index, chunk in enumerate(chunks):
            wire += chunk
            if index in (0, 3, 4):
                quiet |= {len(wire), len(wire) + 1, len(wire) + 2}  # with its CRLF arriving or not
            wire += b"\r\n"
        plain, plain_quiet = b"".join(lines), {0, 6, 5, 6 + len(b"".join(lines[1:4])), len(b"".join(lines[:5]))}
        for chunked, body, expected in ((True, wire, quiet), (False, plain, plain_quiet)):
            found = set()
            for cut in range(len(body) + 1):
                with HueTLSFake() as fake:
                    transport = self.transport(fake)
                    fake.chunked, fake.payload, fake.wire = chunked, body + b"more", body[:cut]
                    events, reason = [], None
                    try:
                        for event in transport.events():
                            events.append(event)
                    except hue.AdapterError as error:
                        reason = error.reason
                self.assertIn(reason, ("events-idle", "read-failed:TimeoutError"), cut)
                self.assertLessEqual(len(events), 1)
                if reason == "events-idle":
                    found.add(cut)
            self.assertEqual(found, expected, chunked)

    def test_cut_event_warns_although_the_area_read_answers(self):
        event = b'id: update-1\ndata: [{"type":"update","data":[]}]\n\n'
        for cut, level in ((0, "INFO"), (len(event) - 1, "WARNING")):
            with self.subTest(cut=cut), HueTLSFake() as fake:
                bridge = hue.HueBridge(self.transport(fake))
                fake.wire = b"%x\r\n%s\r\n" % (cut, event[:cut]) if cut else b""
                try:
                    with patch.object(bridge, "_read_areas") as read:
                        with self.assertLogs(hue.__name__, level="INFO") as logs:
                            bridge.pump_events(limit=1)
                    read.assert_called_once()
                    self.assertEqual([record.levelname for record in logs.records], [level])
                finally:
                    bridge.close()

    def test_refused_stream_open_is_a_read_failure_not_a_malformed_event(self):
        for status, content_type, reason in (
                ("503 Service Unavailable", "text/event-stream", "read-failed:device-unreachable"),
                ("404 Not Found", "application/json", "read-failed:device-unreachable"),
                ("200 OK", "application/json", "events-malformed"),
                ("403 Forbidden", "application/json", "auth")):
            with self.subTest(status=status, content_type=content_type), HueTLSFake() as fake:
                transport = self.transport(fake)
                fake.status, fake.content_type = status, content_type
                with self.assertRaises(hue.AdapterError) as failure:
                    list(transport.events())
                self.assertEqual((failure.exception.word, failure.exception.reason), ("sync-unknown", reason))

    def test_hi_comments_and_empty_frames_are_not_bad_json_or_guard_authority(self):
        with HueTLSFake() as fake:
            fake.chunked, fake.content_type = True, "text/event-stream"
            fake.payload = (b': hi\n\nevent: hi\n\ndata:\n\nevent: hi\ndata: \n\n'
                            b'data:\ndata: \n\n'
                            b'id: update-1\ndata: [{"type":"update","data":[]}]\n\n')
            transport = fake.attach(hue.HueHTTPS(fake.endpoint, context=fake.context,
                bridge_id=fake.bridge_id, bridge_mac=fake.bridge_mac,
                load_credentials=lambda: dict(application_key="synthetic-test-only", client_key="00" * 16)))
            self.assertEqual(list(transport.events()), [("update-1", [dict(type="update", data=[])])])

    def test_comments_renew_socket_idle_timeout_beyond_many_minutes(self):
        now, timeouts = [0], []
        class Raw:
            def read1(self, size):
                now[0] += 59
                return b": hi\n\n"
        class Socket:
            def settimeout(self, value):
                timeouts.append(value)
        with patch.object(hue.time, "monotonic", side_effect=lambda: now[0]):
            reader = hue._DeadlineReader(Raw(), Socket(), 2)
            reader.stream_mode(60)
            for _ in range(12):
                self.assertEqual(reader.read1(6), b": hi\n\n")
        self.assertEqual(now[0], 708)
        self.assertEqual(timeouts, [60] * 12)


if __name__ == "__main__":
    unittest.main()
