"""Idle SSE/REST guard races; synthetic bridge, clock and wire only."""

from dataclasses import asdict
import json
import unittest
from unittest.mock import patch

from service.adapters import hue
from fakes.hue_bridge_fake import HueTLSFake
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
        self.assertEqual(adapter.set_power(False, context=self.context()).error, "sync-unknown")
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
        self.assertTrue(any("reason=deadline" in line for line in logs.output))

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
