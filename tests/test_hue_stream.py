"""Production claim/lifecycle against synthetic CLIP and loopback DTLS only."""

from copy import deepcopy
from dataclasses import replace
import io
import json
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from service.adapters.base import AdapterConfig, AdapterError, DispatchContext
from service.adapters.hue import (
    ClipReply, HueAdapter, HueBridge, HueHTTPS, HueRecoveryJournal, _BridgeHTTPSConnection,
)
from service.adapters.hue_dtls import OpenSSL, encode_frame, rgb16
from service.adapters.hue_stream import HueEntertainment
from fakes.hue_bridge_fake import HueBridgeFake, ref, resource_id
from fakes.hue_calls import call
from test_adapter_hue import frame_for
from test_hue_dtls import AREA, IDENTITY, TEST_PSK, dtls_server, receive

ROOT = "/clip/v2/resource/entertainment_configuration"


class ClipModel(HueBridgeFake):
    """Documented active-area Start no-op and global Stop; no firmware proof."""

    _host = "127.0.0.1"

    def __init__(self):
        super().__init__()
        self.actions, self.http = [], []
        self.race = self.takeover_after = False
        self.bad_ack = self.lost_ack = self.expire_claim = False
        self.hook = None
        self._synthetic_client = TEST_PSK

    def _key(self):
        return "synthetic-test-only"

    def _load(self):
        return dict(application_key=self._key(), client_key=TEST_PSK)

    def stream_request(self, *args, **kwargs):
        return self.request(*args, **kwargs)

    def request(self, method, path, body=None, *, timeout=2, **kwargs):
        self.http.append((method, path, deepcopy(body), self.clock().mono, timeout))
        if self.hook:
            self.hook(method, path, body)
        if path == "/auth/v1":
            return ClipReply(200, dict(application_id=IDENTITY))
        if method == "PUT" and path.startswith(ROOT + "/"):
            area = next(a for a in self.resources["entertainment_configuration"] if a["id"] == path.rsplit("/", 1)[1])
            action = body["action"]
            self.actions.append(action)
            if self.race and action == "start":
                self.external()
            if action == "start":
                allowed = True  # active-area Start acknowledges without changing owner
                if area["status"] == "inactive" and area.get("active_streamer") is None:
                    area.update(status="active", active_streamer=dict(rid=IDENTITY, rtype="auth_v1"))
                    if self.takeover_after:
                        self.external()
            else:
                allowed = True  # raw CLIP Stop is unconditional and global
                for item in self.resources["entertainment_configuration"]:
                    item.update(status="inactive")
                    item.pop("active_streamer", None)
            if self.expire_claim:
                self.clock.advance(timeout)
            if self.lost_ack:
                raise TimeoutError("synthetic lost reply")
            if self.bad_ack:
                return ClipReply(204, None)
            return ClipReply(200, dict(errors=[], data=[dict(rid=area["id"], rtype="entertainment_configuration")])) if allowed else ClipReply(
                403, dict(errors=[dict(description="synthetic busy owner")], data=[]))
        return super().request(method, path, body, timeout=timeout,
                               application_key=kwargs.get("application_key"))


class MemoryClient:
    def __init__(self):
        self.frames, self.closed = [], False

    def write(self, frame, *, timeout):
        if self.closed:
            raise AdapterError("device-unreachable")
        self.frames.append(frame)

    def close(self):
        self.closed = True


class CodecModel:
    """Lifecycle oracle; separate tests use real OpenSSL, including house Start."""

    def __init__(self):
        self.clients = []
        self.hook = None

    def connect(self, *args, **kwargs):
        client = MemoryClient()
        self.clients.append(client)
        if self.hook:
            self.hook()
        return client


class CommissionedStream(HueEntertainment):
    """TEST ONLY: opens the operator commissioning gate for synthetic evidence."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.commissioned = True


def make_stream_seam(test, *, library=None, port=2100, model=None):
    model = model or ClipModel()
    bridge = HueBridge(model, clock=model.clock, wait=model.clock.advance)
    codec = library or CodecModel()
    stream = bridge._stream = CommissionedStream(bridge, model, codec, port=port)
    adapter = HueAdapter(AdapterConfig("area", "hue", credential_owner="reference"),
                         bridge=bridge, binding=model.binding)
    call(adapter, "refresh", "health")
    call(adapter, "refresh", "layout")
    test.addCleanup(bridge.close)
    return adapter, model, bridge, stream, codec


class Claims(unittest.TestCase):
    def setUp(self):
        self.adapter, self.model, self.bridge, self.stream, self.codec = make_stream_seam(self)

    def start(self, **kwargs):
        return self.adapter.apply_colours(frame_for(self.adapter), start=True,
            context=DispatchContext(self.model.clock().mono + 3, lambda: True), **kwargs)

    def test_idle_claim_is_proven_before_frames_and_release_is_local(self):
        self.assertIsNone(self.start().error)
        self.assertEqual(self.model.actions, ["start"])
        self.assertTrue(self.stream.owns(AREA, dict(rid=IDENTITY, rtype="auth_v1")))
        self.assertEqual(len(self.codec.clients[0].frames), 1)
        before = self.model.clock().mono
        result = self.adapter.set_power(False, context=DispatchContext(before + 3, lambda: True))
        self.assertIsNone(result.error)
        self.assertEqual(self.model.actions, ["start"])
        self.assertTrue(self.codec.clients[0].closed)
        self.assertFalse(self.stream.owns(AREA, dict(rid=IDENTITY, rtype="auth_v1")))
        self.assertEqual(self.model.area()["status"], "active")
        self.assertEqual(self.model.commands, [])
        self.assertEqual(self.model.clock().mono, before)  # release performs no wait/read
        self.assertTrue(self.stream.releasing(self.adapter.binding))
        self.assertIsNone(self.adapter.truth().connection["blocked"])

    def test_busy_and_overlapping_owner_never_get_start_or_stop(self):
        for number in (1, 2):
            with self.subTest(number=number):
                self.model.external(number)
                result = self.start()
                self.assertEqual(result.error, "syncing")
                self.assertEqual(self.model.actions, [])
                self.assertEqual(self.codec.clients, [])
                self.model.idle(number)
                call(self.adapter, "refresh", "health")

    def test_streamer_on_inactive_area_is_unknown_and_refused(self):
        self.model.area()["active_streamer"] = ref("auth_v1", 701)
        self.assertEqual(self.start().error, "sync-unknown")
        self.assertEqual(self.model.actions, [])

    def test_channel_cap_is_advertised_and_enforced_before_any_claim(self):
        for count in (20, 21):
            with self.subTest(channels=count):
                model = ClipModel()
                strip_count = count - 2
                model.binding = replace(model.binding, channels=tuple((i, i) for i in range(count)),
                                        strip_order=tuple(range(strip_count)))
                model.area()["channels"] = [dict(channel_id=i, position=dict(x=i / count, y=0, z=0), members=[
                    dict(service=dict(rtype="entertainment", rid=model.binding.elements[
                        0 if i < strip_count else i - strip_count + 1].service),
                         index=i if i < strip_count else 0)]) for i in range(count)]
                model.resources["entertainment"][0]["segments"]["segments"] = [
                    dict(start=i * 3, length=3) for i in range(strip_count)]
                adapter, _, bridge, stream, codec = make_stream_seam(self, model=model)
                self.assertEqual(adapter.read_layout().status, "ready")
                self.assertEqual(adapter.capabilities().spatial, count == 20)
                before = len(model.http)
                if count > 20:
                    bridge._leases[AREA] = adapter  # private seam must refuse, too
                    with self.assertRaisesRegex(AdapterError, "unsupported"):
                        stream.claim_if_idle(AREA, timeout=1)
                    self.assertEqual(len(model.http), before)  # not even identity/guard HTTP
                    self.assertNotIn(AREA, stream._claimed)
                    bridge._leases.clear()
                result = adapter.apply_colours(frame_for(adapter), start=True,
                    context=DispatchContext(model.clock().mono + 3, lambda: True))
                self.assertEqual(result.error, None if count == 20 else "unsupported")
                self.assertEqual(model.actions, ["start"] if count == 20 else [])
                self.assertEqual(len(codec.clients), int(count == 20))

    def test_claim_race_is_refused_and_foreign_stream_is_never_stopped(self):
        self.model.race = True
        result = self.start()
        self.assertEqual(result.error, "syncing")
        self.assertEqual(result.outcome, "definitely-rejected")
        self.assertEqual(self.model.actions, ["start"])
        self.assertEqual(self.model.area()["active_streamer"], ref("auth_v1", 701))
        self.assertEqual(self.codec.clients, [])
        self.assertFalse(self.stream.owns(AREA, ref("auth_v1", 701)))

    def test_foreign_readback_after_ack_releases_local_only(self):
        self.model.takeover_after = True
        result = self.start()
        self.assertEqual(result.error, "syncing")
        self.assertEqual(self.model.actions, ["start"])
        self.assertEqual(self.codec.clients, [])
        self.assertEqual(self.model.area()["active_streamer"], ref("auth_v1", 701))

    def test_missing_ownership_readback_is_uncertain(self):
        def missing_owner(method, path, body):
            if method == "GET" and path == ROOT and self.model.actions:
                self.model.area()["active_streamer"] = None
        self.model.hook = missing_owner
        result = self.start()
        self.assertEqual(result.error, "ambiguous-command")
        self.assertIsNotNone(self.adapter.snapshot().quarantine)
        self.assertEqual(self.model.actions, ["start"])
        self.assertEqual(self.codec.clients, [])

    def test_sync_box_takeover_during_release_drops_pending_look(self):
        self.assertIsNone(self.start().error)
        result = self.adapter.set_power(False, context=DispatchContext(self.model.clock().mono + 3, lambda: True))
        self.assertIsNone(result.error)
        self.model.external()
        self.model.event(self.bridge, self.model.area())
        self.assertEqual(self.stream._looks, {})  # even the first foreign event cancels it
        call(self.adapter, "refresh", "health")
        self.assertTrue(self.codec.clients[0].closed)
        self.assertEqual(self.model.area()["active_streamer"], ref("auth_v1", 701))
        self.assertEqual(self.adapter.truth().connection["blocked"], "syncing")
        result = self.start()
        self.assertEqual((result.error, result.outcome), ("syncing", "not-sent"))
        self.assertEqual(self.stream._looks, {})
        self.assertEqual(self.model.commands, [])
        self.assertEqual(self.model.actions, ["start"])

    def test_external_takeover_cancels_dtls_and_forbids_release(self):
        self.assertIsNone(self.start().error)
        self.model.external()
        self.model.event(self.bridge, self.model.area())
        self.assertTrue(self.codec.clients[0].closed)
        self.assertEqual(self.model.actions, ["start"])
        result = self.adapter.set_power(False, context=DispatchContext(self.model.clock().mono + 3, lambda: True))
        self.assertEqual(result.error, "syncing")
        self.assertEqual(self.model.actions, ["start"])

    def test_event_loss_cancels_locally_and_never_resumes(self):
        self.assertIsNone(self.start().error)
        self.bridge.event_lost()
        self.assertTrue(self.codec.clients[0].closed)
        result = self.adapter.apply_colours(frame_for(self.adapter),
            context=DispatchContext(self.model.clock().mono + 3, lambda: True))
        self.assertIsNotNone(result.error)
        self.assertEqual(len(self.codec.clients[0].frames), 1)
        self.assertEqual(self.model.actions, ["start"])

    def test_cancellation_during_handshake_cannot_install_or_send(self):
        self.codec.hook = self.bridge.event_lost
        self.assertIsNotNone(self.start().error)
        self.assertTrue(self.codec.clients[0].closed)
        self.assertEqual(self.codec.clients[0].frames, [])
        self.assertEqual(self.stream._sessions, {})

    def test_send_fence_bridge_lock_orders_with_event_loss_and_ingest(self):
        # Based on the r2 ABBA probe. Exercise session installation and a
        # continuing session. Events establish the interleaving; timeouts abort
        # stalled waits and never stand in for the expected behavior.
        for connected in (False, True):
            with self.subTest(connected=connected):
                adapter, model, bridge, stream, codec = make_stream_seam(self)
                self.assertIsNone(adapter.apply_colours(frame_for(adapter), start=True,
                    context=DispatchContext(model.clock().mono + 3, lambda: True)).error)
                model.event(bridge, model.area())
                if not connected:
                    stream._sessions.pop(AREA).close()
                fence_entered, bridge_held = threading.Event(), threading.Event()
                failures, results = [], []

                def fence():
                    if not fence_entered.is_set():
                        if stream._lock._is_owned():
                            failures.append("fence entered under stream lock")
                        fence_entered.set()
                        if not bridge_held.wait(2):
                            failures.append("event worker did not acquire bridge lock")
                            return False
                    if not bridge._lock.acquire(timeout=1):
                        failures.append("fence blocked on bridge lock: ABBA")
                        return False
                    try:
                        adapter.truth()  # the API's dispatch fence reads truth
                    finally:
                        bridge._lock.release()
                    return True

                def send():
                    adapter._calls.active = dict(context=DispatchContext(model.clock().mono + 3, fence))
                    try:
                        results.append(stream.send(AREA, tuple((wire, dict(hue=0, sat=100))
                            for wire, _ in adapter.binding.channels), brightness=80, timeout=3))
                    except Exception as error:
                        failures.append(type(error).__name__)
                    finally:
                        del adapter._calls.active

                def events():
                    if not fence_entered.wait(2):
                        failures.append("send did not reach fence")
                        return
                    with bridge._lock:
                        bridge_held.set()
                        bridge.event_lost()
                        model.event(bridge, model.area())  # ingest_event, under bridge lock

                workers = [threading.Thread(target=target, daemon=True) for target in (send, events)]
                for worker in workers:
                    worker.start()
                for worker in workers:
                    worker.join(4)
                self.assertFalse(any(worker.is_alive() for worker in workers), "send/event deadlock")
                self.assertTrue(fence_entered.is_set())
                self.assertEqual(failures, [])
                self.assertEqual(results, [False])
                self.assertEqual(stream._sessions, {})
                self.assertTrue(all(client.closed for client in codec.clients))
                self.assertEqual(sum(len(client.frames) for client in codec.clients), 1)

    def test_stalled_frame_bounds_cancel_while_bridge_lock_is_held(self):
        self.assertIsNone(self.start().error)
        client = self.codec.clients[0]
        writing, unblock, cancelled = threading.Event(), threading.Event(), threading.Event()
        timeouts, elapsed, errors = [], [], []

        def stalled_write(frame, *, timeout):
            timeouts.append(timeout)
            writing.set()
            unblock.wait(timeout)  # synthetic peer never becomes writable
            raise AdapterError("device-unreachable")

        def send():
            try:
                self.stream.send(AREA, tuple((wire, dict(hue=0, sat=100))
                    for wire, _ in self.adapter.binding.channels), brightness=80, timeout=3)
            except AdapterError as error:
                errors.append(error.word)

        def cancel():
            with self.bridge._lock:
                began = time.monotonic()
                self.stream.cancel(AREA)
                elapsed.append(time.monotonic() - began)
                cancelled.set()

        client.write = stalled_write
        sender = threading.Thread(target=send, daemon=True)
        canceller = threading.Thread(target=cancel, daemon=True)
        sender.start()
        try:
            self.assertTrue(writing.wait(1), "frame did not reach the stalled peer")
            canceller.start()
            self.assertTrue(cancelled.wait(.5), "cancel exceeded the 0.25 s write bound plus scheduling margin")
        finally:
            unblock.set()
            sender.join(2)
            if canceller.ident is not None:
                canceller.join(2)
        self.assertFalse(sender.is_alive() or canceller.is_alive())
        self.assertEqual(len(timeouts), 1)
        self.assertGreater(timeouts[0], 0)
        self.assertLessEqual(timeouts[0], .25)
        self.assertLess(elapsed[0], .5)
        self.assertEqual(errors, ["device-unreachable"])
        self.assertTrue(client.closed)
        self.assertEqual(len(client.frames), 1)
        self.assertEqual(self.stream._sessions, {})
        self.assertNotIn("stop", self.model.actions)

    def test_claim_uncertainty_is_quarantined_never_retried(self):
        for field in ("bad_ack", "lost_ack", "expire_claim"):
            with self.subTest(field=field):
                adapter, model, _, _, codec = make_stream_seam(self)
                setattr(model, field, True)
                result = adapter.apply_colours(frame_for(adapter), start=True,
                    context=DispatchContext(model.clock().mono + 3, lambda: True))
                self.assertEqual(result.error, "ambiguous-command")
                self.assertIsNotNone(adapter.snapshot().quarantine)
                self.assertEqual(model.actions, ["start"])
                self.assertEqual(codec.clients, [])

    def test_stream_20hz_rest_and_claim_budgets(self):
        self.assertIsNone(self.start().error)
        self.model.http.clear()
        self.model.event(self.bridge, self.model.area())
        frame = frame_for(self.adapter)
        now = self.model.clock().mono
        self.bridge._next_stream = now + .05
        for _ in range(10):
            result = self.adapter.apply_colours(frame, context=DispatchContext(now + 3, lambda: True))
            self.assertEqual(result.error, "deadline-exceeded")
        self.assertEqual(len(self.codec.clients[0].frames), 1)
        self.model.clock.advance(.05)
        self.assertIsNone(self.adapter.apply_colours(frame,
            context=DispatchContext(self.model.clock().mono + 3, lambda: True)).error)
        self.assertEqual(len(self.codec.clients[0].frames), 2)
        self.assertEqual(self.model.http, [])
        before = self.model.clock().mono
        self.assertIsNone(self.adapter.set_power(False,
            context=DispatchContext(before + 3, lambda: True)).error)
        self.assertEqual(self.model.http, [])  # local release consumes no REST/claim budget
        self.assertEqual(self.model.clock().mono, before)

    def test_receipt_exhaustion_sends_nothing(self):
        now = self.model.clock().mono
        self.bridge._next_claim = now + 3
        result = self.start()
        self.assertEqual(result.error, "deadline-exceeded")
        self.assertEqual(self.model.actions, [])
        self.assertEqual(self.codec.clients, [])

    def test_internal_read_expiry_is_not_sent_without_quarantine(self):
        self.model.hook = lambda method, path, body: self.model.clock.advance(1) if path == "/auth/v1" else None
        result = self.start()
        self.assertEqual((result.error, result.outcome), ("deadline-exceeded", "not-sent"))
        self.assertIsNone(self.adapter.snapshot().quarantine)
        self.assertEqual(self.model.actions, [])

    def test_unauthorized_identity_revokes_pairing_before_start(self):
        request = self.model.request
        def unauthorized(method, path, body=None, **kwargs):
            return ClipReply(401, dict(errors=[], data=[])) if path == "/auth/v1" else request(method, path, body, **kwargs)
        self.model.request = unauthorized
        self.assertEqual(self.start().error, "not-paired")
        self.assertFalse(self.bridge.direct_paired)
        self.assertEqual(self.model.actions, [])
        self.assertIsNone(self.adapter.snapshot().quarantine)

    def test_slow_initial_handshake_cannot_burst_following_frame(self):
        self.codec.hook = lambda: self.model.clock.advance(.3)
        self.assertIsNone(self.start().error)
        frame = frame_for(self.adapter)
        result = self.adapter.apply_colours(frame,
            context=DispatchContext(self.model.clock().mono + 3, lambda: True))
        self.assertEqual(result.error, "deadline-exceeded")
        self.assertEqual(len(self.codec.clients[0].frames), 1)

    def test_context_fence_survives_https_worker_thread_boundary(self):
        admitted = [True]
        self.bridge._leases[AREA] = self.adapter
        self.adapter._calls.active = dict(context=DispatchContext(self.model.clock().mono + 3, lambda: admitted[0]))
        scope = self.stream._scope(AREA, 1)
        del self.adapter._calls.active
        admitted[0] = False
        result = []
        worker = threading.Thread(target=lambda: result.append(scope[3]()))
        worker.start()
        worker.join(1)
        self.assertEqual(result, [False])

    def test_validated_own_sse_during_claim_does_not_cancel(self):
        request = self.model.request
        def with_event(method, path, body=None, **kwargs):
            reply = request(method, path, body, **kwargs)
            if method == "PUT" and body == {"action": "start"}:
                self.model.event(self.bridge, self.model.area())
            return reply
        self.model.request = with_event
        self.assertIsNone(self.start().error)
        self.assertEqual(len(self.codec.clients[0].frames), 1)

    def test_auth_identity_is_required_and_never_guessed(self):
        request = self.model.request
        def invalid_identity(method, path, body=None, **kwargs):
            return ClipReply(200, dict(application_id="invalid")) if path == "/auth/v1" else request(method, path, body, **kwargs)
        self.model.request = invalid_identity
        self.assertEqual(self.start().error, "syncing")
        self.assertEqual(self.model.actions, [])


class ReleasePolicy(unittest.TestCase):
    setUp = Claims.setUp
    start = Claims.start
    # Reuse the production seam setup, without rerunning the claim test class.
    def stop(self, on=False, **kwargs):
        return self.adapter.set_power(on, stop=True,
            context=DispatchContext(self.model.clock().mono + 3, lambda: True), **kwargs)

    def test_deleted_streaming_or_releasing_area_does_not_block_disjoint_start(self):
        for releasing in (False, True):
            with self.subTest(releasing=releasing):
                adapter, model, bridge, stream, codec = make_stream_seam(self)
                binding = model.add_disjoint_area()
                other = HueAdapter(AdapterConfig("other", "hue", credential_owner="reference"),
                                   bridge=bridge, binding=binding)
                call(other, "refresh", "health")
                call(other, "refresh", "layout")
                context = lambda: DispatchContext(model.clock().mono + 3, lambda: True)
                self.assertIsNone(adapter.apply_colours(frame_for(adapter), start=True, context=context()).error)
                if releasing:
                    self.assertIsNone(adapter.set_power(False, stop=True, context=context()).error)
                    self.assertIn(AREA, stream._releasing)
                    self.assertIn(AREA, stream._looks)
                model.resources["entertainment_configuration"] = [
                    area for area in model.resources["entertainment_configuration"] if area["id"] != AREA]
                bridge._read_areas(model.clock().mono + 2)
                self.assertTrue(codec.clients[0].closed)
                for states in (stream._sessions, stream._sequences, stream._claimed,
                               stream._releasing, stream._looks):
                    self.assertNotIn(AREA, states)
                self.assertFalse(stream.releasing(other.binding))
                stream.drop_look(other.binding)
                self.assertIsNone(other.apply_colours(frame_for(other), start=True, context=context()).error)
                self.assertEqual(model.actions, ["start", "start"])

    def test_sparse_area_event_keeps_other_area_session_and_claim(self):
        self.assertIsNone(self.start().error)
        # Healthy events are required for the sparse path to reach observe().
        self.bridge._events_healthy = True
        seen, observe = [], self.stream.observe
        def record(areas, *args, **kwargs):
            seen.append((sorted(areas), kwargs.get("complete", args[0] if args else False)))
            return observe(areas, *args, **kwargs)
        self.stream.observe = record
        self.model.event(self.bridge, self.model.area(2))
        self.assertEqual(seen, [([resource_id(2)], False)])
        self.assertIn(AREA, self.stream._sessions)
        self.assertIn(AREA, self.stream._claimed)
        self.assertFalse(self.codec.clients[0].closed)

    def test_release_and_look_checks_skip_absent_areas_before_collection_cleanup(self):
        missing = resource_id(99)
        self.stream._releasing[missing] = [self.model.clock().mono, False]
        self.stream._looks[missing] = (self.adapter, dict(on=False))
        self.assertFalse(self.stream.releasing(self.adapter.binding))
        self.stream.drop_look(self.adapter.binding)
        self.assertIn(missing, self.stream._looks)
        self.bridge._read_areas(self.model.clock().mono + 2)
        self.assertNotIn(missing, self.stream._releasing)
        self.assertNotIn(missing, self.stream._looks)

    def test_latest_pending_look_waits_for_inactive_then_uses_two_second_fade(self):
        self.assertIsNone(self.start().error)
        self.assertIsNone(self.stop(False).error)
        self.assertIsNone(self.stop(True, colour=dict(ct=370), brightness=127).error)
        self.assertEqual(self.model.commands, [])
        # Session-ending member state is attributed locally, not foreign.
        generation = self.adapter.snapshot().generation
        member = dict(id=self.adapter.binding.elements[0].light, type="light",
                      mode="normal", on=dict(on=False), dimming=dict(brightness=10))
        self.model.event(self.bridge, member)
        self.assertEqual(self.adapter.snapshot().generation, generation)
        self.assertEqual(len(self.stream._looks), 1)
        self.model.idle()
        call(self.adapter, "refresh", "health")
        self.assertFalse(self.stream.releasing(self.adapter.binding))
        self.assertEqual(len(self.model.commands), len(self.adapter.binding.elements))
        self.assertTrue(all(c.fields["on"]["on"] for c in self.model.commands))
        self.assertTrue(all(c.fields["dynamics"] == dict(duration=2000) for c in self.model.commands))
        self.assertEqual(self.model.actions, ["start"])
        self.assertEqual(self.stream._looks, {})

    def test_delayed_light_on_retains_exact_a12_percent(self):
        for percent in (30, 1):
            with self.subTest(percent=percent):
                adapter, model, bridge, stream, codec = make_stream_seam(self)
                context = lambda: DispatchContext(model.clock().mono + 3, lambda: True)
                self.assertIsNone(adapter.apply_colours(frame_for(adapter), start=True, context=context()).error)
                self.assertIsNone(adapter.set_power(False, stop=True, context=context()).error)
                self.assertIsNone(adapter.set_power(True, stop=True, colour=dict(ct=370),
                    brightness=round(percent * 254 / 100), brightness_percent=percent, context=context()).error)
                self.assertEqual(model.commands, [])
                self.assertEqual(stream._looks[adapter.binding.area][1]["brightness_percent"], percent)
                model.idle()
                call(adapter, "refresh", "health")
                self.assertEqual(len(model.commands), len(adapter.binding.elements))
                self.assertTrue(all(c.fields["dimming"]["brightness"] == percent for c in model.commands))
                self.assertEqual(stream._looks, {})

    def test_overlapping_release_keeps_look_under_requesting_area_until_inactive(self):
        self.assertIsNone(self.start().error)
        self.assertIsNone(self.stop().error)
        self.stream._looks.clear()
        overlap = self.model.area(2)
        overlap["channels"] = deepcopy(self.model.area()["channels"])
        self.bridge._areas[overlap["id"]] = deepcopy(overlap)
        intent = dict(on=True, colour=dict(ct=370), brightness=127)
        with patch.object(self.adapter, "binding", replace(self.adapter.binding, area=overlap["id"])):
            self.assertTrue(self.stream.defer_look(self.adapter, intent))
            self.assertEqual(self.stream._looks, {overlap["id"]: (self.adapter, intent)})
            self.bridge.finish_releases(self.model.clock().mono + 3)
            self.assertEqual(self.model.commands, [])
            self.model.idle()
            call(self.adapter, "refresh", "health")
            self.assertEqual(len(self.model.commands), len(self.adapter.binding.elements))
            self.assertTrue(all(c.fields["on"]["on"] and c.fields["dynamics"] == dict(duration=2000)
                                for c in self.model.commands))
            self.assertEqual(self.stream._looks, {})

    def test_overlap_look_expires_only_when_all_matching_releases_time_out(self):
        now = self.model.clock().mono
        overlap = resource_id(2)
        self.stream._releasing = {AREA: [now - 15, False], overlap: [now, False]}
        with patch.object(self.adapter, "binding", replace(self.adapter.binding, area=resource_id(99))):
            intent = dict(on=False, colour=None, brightness=200)
            with self.assertLogs("service.adapters.hue_stream", level="WARNING"):
                self.assertTrue(self.stream.defer_look(self.adapter, intent))
            self.assertIn(self.adapter.binding.area, self.stream._looks)
            self.model.clock.advance(15)
            with self.assertLogs("service.adapters.hue_stream", level="WARNING"):
                self.stream.expire()
            self.assertEqual(self.stream._looks, {})
            self.assertTrue(self.stream.defer_look(self.adapter, intent))
            self.assertEqual(self.stream._looks, {})

    def test_ordered_inactive_event_finishes_release_without_dispatching_from_event(self):
        self.assertIsNone(self.start().error)
        self.model.event(self.bridge, self.model.area())  # establish ordered stream
        self.assertIsNone(self.stop().error)
        self.model.idle()
        self.model.event(self.bridge, self.model.area())
        self.assertFalse(self.stream.releasing(self.adapter.binding))
        self.assertEqual(self.model.commands, [])
        self.bridge.finish_releases(self.model.clock().mono + 3)
        self.assertEqual(len(self.model.commands), len(self.adapter.binding.elements))
        self.assertEqual(self.model.actions, ["start"])

    def test_event_after_loss_cannot_finish_release_until_authoritative_read(self):
        self.assertIsNone(self.start().error)
        self.bridge.event_lost()
        self.model.idle()
        self.model.event(self.bridge, self.model.area())
        self.model.event(self.bridge, self.model.area())
        self.assertTrue(self.stream.releasing(self.adapter.binding))
        call(self.adapter, "refresh", "health")
        self.assertFalse(self.stream.releasing(self.adapter.binding))
        self.assertEqual(self.model.actions, ["start"])

    def test_start_cancels_pending_look_but_preserves_projection_and_refuses_overlap(self):
        self.assertIsNone(self.start().error)
        self.assertIsNone(self.stop().error)
        before = (self.adapter.snapshot().generation, self.adapter.read_frame(), self.adapter.truth())
        result = self.start()
        self.assertEqual((result.error, result.outcome), ("sync-unknown", "not-sent"))
        self.assertEqual((self.adapter.snapshot().generation, self.adapter.read_frame(), self.adapter.truth()), before)
        self.assertEqual(self.stream._looks, {})
        with patch.object(self.adapter, "binding", replace(self.adapter.binding, area=resource_id(2))):
            self.assertEqual(self.start().error, "sync-unknown")
        self.model.idle()
        call(self.adapter, "refresh", "health")
        self.assertEqual(self.model.commands, [])  # new Start cancelled the pending look

    def test_timeout_once_drops_look_and_refuses_until_inactive(self):
        self.assertIsNone(self.start().error)
        self.assertIsNone(self.stop().error)
        began = self.stream._releasing[AREA][0]
        self.model.clock.advance(began + 14.999 - self.model.clock().mono)
        self.stream.expire()
        self.assertTrue(self.stream._looks)
        self.model.clock.advance(.001)
        with self.assertLogs("service.adapters.hue_stream", level="WARNING") as logs:
            self.stream.expire()
            self.model.clock.advance(30)
            self.stream.expire()
            call(self.adapter, "refresh", "health")
        self.assertEqual(logs.output, ["WARNING:service.adapters.hue_stream:hue-release-timeout"])
        self.assertEqual(self.stream._looks, {})
        self.assertEqual(self.start().error, "sync-unknown")
        self.model.idle()
        call(self.adapter, "refresh", "health")
        self.assertFalse(self.stream.releasing(self.adapter.binding))
        self.assertEqual(self.model.commands, [])
        self.assertEqual(self.model.actions, ["start"])

    def test_release_timeout_runs_even_when_reads_fail_without_a_live_lease(self):
        self.assertIsNone(self.start().error)
        self.assertIsNone(self.stop().error)
        self.bridge._leases.clear()  # startup own-residual also has no local lease
        self.model.offline = True
        self.model.clock.advance(15)
        with self.assertLogs("service.adapters.hue_stream", level="WARNING") as logs:
            for _ in range(2):
                with self.assertRaises(AdapterError):
                    self.bridge._read_areas(self.model.clock().mono + 2)
        self.assertEqual(logs.output, ["WARNING:service.adapters.hue_stream:hue-release-timeout"])
        self.assertEqual(self.stream._looks, {})
        self.assertEqual(self.start().error, "sync-unknown")
        self.assertEqual(self.model.commands, [])
        self.assertEqual(self.model.actions, ["start"])

    def test_late_inactive_read_cannot_resurrect_timed_out_look(self):
        self.assertIsNone(self.start().error)
        self.assertIsNone(self.stop().error)
        self.model.clock.advance(16)
        self.model.idle()
        with self.assertLogs("service.adapters.hue_stream", level="WARNING"):
            call(self.adapter, "refresh", "health")
        self.assertEqual(self.model.commands, [])
        self.assertEqual(self.stream._looks, {})

    def test_restart_own_residual_is_known_private_and_never_resumes(self):
        self.assertIsNone(self.start().error)
        self.bridge.close()
        bridge = HueBridge(self.model, clock=self.model.clock, wait=self.model.clock.advance)
        self.addCleanup(bridge.close)
        stream = bridge._stream = CommissionedStream(bridge, self.model, self.codec)
        adapter = HueAdapter(AdapterConfig("area", "hue", credential_owner="reference"),
                             bridge=bridge, binding=self.model.binding)
        call(adapter, "refresh", "health")
        call(adapter, "refresh", "layout")
        self.assertTrue(stream.releasing(adapter.binding))
        self.assertIsNone(adapter.truth().connection["blocked"])
        self.assertNotIn(IDENTITY, repr(adapter.snapshot()))
        self.assertNotIn(IDENTITY, repr(adapter.guard_observation(at=self.model.clock())))
        result = adapter.apply_colours(frame_for(adapter), start=True,
            context=DispatchContext(self.model.clock().mono + 3, lambda: True))
        self.assertEqual(result.error, "sync-unknown")
        self.assertEqual(len(self.codec.clients), 1)
        self.assertIsNone(adapter.set_power(False,
            context=DispatchContext(self.model.clock().mono + 3, lambda: True)).error)
        self.assertEqual(self.model.commands, [])
        self.model.idle()
        call(adapter, "refresh", "health")
        self.assertEqual(len(self.model.commands), len(adapter.binding.elements))
        self.assertEqual(self.model.actions, ["start"])

    def test_foreign_overlap_during_release_drops_look(self):
        self.assertIsNone(self.start().error)
        self.assertIsNone(self.stop().error)
        self.model.external(2)
        self.model.event(self.bridge, self.model.area(2))
        self.assertEqual(self.stream._looks, {})
        call(self.adapter, "refresh", "health")
        self.assertEqual(self.adapter.truth().connection["blocked"], "syncing")
        self.assertEqual(self.stream._looks, {})
        self.model.idle()
        call(self.adapter, "refresh", "health")
        self.assertEqual(self.model.commands, [])
        self.assertEqual(self.model.actions, ["start"])

    def test_sparse_inactive_event_clears_foreign_streamer_without_renewing_guard(self):
        self.model.external()
        call(self.adapter, "refresh", "health")
        self.model.event(self.bridge, self.model.area())
        self.assertEqual(self.adapter.truth().connection["blocked"], "syncing")
        observed_at = self.bridge._guard_at
        self.model.clock.advance(.1)
        self.model.event(self.bridge, dict(id=AREA, type="entertainment_configuration", status="inactive"))
        self.assertNotIn("active_streamer", self.bridge._areas[AREA])
        self.assertEqual(self.bridge._guard_at, observed_at)
        self.assertEqual(self.bridge._guard(self.adapter, self.model.clock()), (True, False))
        self.assertIsNone(self.adapter.truth().connection["blocked"])
        self.assertEqual(self.model.actions, [])

    def test_inactive_member_change_is_foreign_again(self):
        self.assertIsNone(self.start().error)
        self.assertIsNone(self.stop().error)
        self.model.idle()
        call(self.adapter, "refresh", "health")
        generation = self.adapter.snapshot().generation
        self.model.event(self.bridge, dict(id=self.adapter.binding.elements[0].light, type="light",
                                         on=dict(on=True), dimming=dict(brightness=17)))
        self.assertGreater(self.adapter.snapshot().generation, generation)

    def test_raw_fake_stop_is_unconditional_and_global(self):
        self.model.external()
        self.model.external(2)
        self.model.external(3)
        self.model.stream_request("PUT", ROOT + "/" + AREA, dict(action="stop"))
        for area in self.model.resources["entertainment_configuration"]:
            self.assertEqual(area["status"], "inactive")
            self.assertIsNone(area.get("active_streamer"))



class RealCodecSeam(unittest.TestCase):
    def test_adapter_scene_uses_real_codec(self):
        library = OpenSSL.load()
        if library is None:
            self.skipTest("OpenSSL 3 shared libraries unavailable for real adapter codec seam")
        with dtls_server(self) as (process, port):
            adapter, model, _, _, _ = make_stream_seam(self, library=library, port=port)
            frame = frame_for(adapter, colour=dict(hue=120, sat=100))
            result = adapter.apply_colours(frame, start=True,
                context=DispatchContext(model.clock().mono + 3, lambda: True))
            self.assertIsNone(result.error)
            inverse = {local: wire for wire, local in model.binding.channels}
            expected = encode_frame(AREA, 0, tuple((inverse[int(s.point.split(":")[1])],
                rgb16(s.colour, frame.settings.brightness)) for s in frame.samples))
            receive(self, process, expected)
            self.assertEqual(model.actions, ["start"])
            self.assertEqual(model.commands, [])


class TransportBoundary(unittest.TestCase):
    def test_production_gate_stays_closed_for_documented_unconditional_stop(self):
        model = ClipModel()
        bridge = HueBridge(model, clock=model.clock, wait=model.clock.advance)
        self.addCleanup(bridge.close)
        bridge._stream = HueEntertainment(bridge, model, CodecModel())
        adapter = HueAdapter(AdapterConfig("area", "hue", credential_owner="reference"),
                             bridge=bridge, binding=model.binding)
        call(adapter, "refresh", "health")
        call(adapter, "refresh", "layout")
        self.assertFalse(bridge.stream_supported)
        result = adapter.apply_colours(frame_for(adapter), start=True,
            context=DispatchContext(model.clock().mono + 3, lambda: True))
        self.assertEqual(result.error, "unsupported")
        self.assertEqual(model.actions, [])
        self.assertTrue(bridge._stream.release_if_owned(AREA, timeout=1))
        self.assertFalse(HueEntertainment.reviewed_nonstealing)
        # A plain Stop really can end someone else's stream in the public API
        # model. Rejecting that race in a fake would fabricate the missing proof.
        model.external()
        reply = model.stream_request("PUT", ROOT + "/" + AREA, dict(action="stop"))
        self.assertEqual(reply.status, 200)
        self.assertEqual(model.area()["status"], "inactive")

    def transport(self, *, identity=IDENTITY, connect=lambda: None):
        sent = []
        class Response:
            status = 200
            def read(self, limit):
                return json.dumps(dict(errors=[], data=[dict(rid=AREA, rtype="entertainment_configuration")])).encode()
            def getheader(self, name):
                return identity if name == "hue-application-id" else None
        class Connection:
            def connect(self):
                connect()
            def request(self, method, path, body, headers):
                sent.append((method, path, body))  # synthetic body only; never retain headers
            def getresponse(self):
                return Response()
            def close(self):
                pass
        transport = HueHTTPS(load_credentials=lambda: dict(application_key="synthetic-test-only", client_key=TEST_PSK))
        transport._connection = lambda timeout: Connection()
        return transport, sent

    def test_private_commissioning_flag_is_explicit_and_default_closed(self):
        model = ClipModel()
        bridge = HueBridge(model, clock=model.clock)
        self.addCleanup(bridge.close)
        for value in ("", "true", "0", "1"):
            with self.subTest(value=value), patch.dict("os.environ", dict(LIGHTYCON_HUE_STREAM_COMMISSIONED=value)), \
                    patch.object(OpenSSL, "load", return_value=CodecModel()) as load:
                stream = HueEntertainment(bridge, model)
                self.assertEqual(stream.admitted, value == "1")
                self.assertFalse(stream.reviewed_nonstealing)
                self.assertEqual(stream.codec_available, value == "1")
                self.assertEqual(load.call_count, int(value == "1"))

    def test_commissioned_construction_probes_codec_once_before_advertising_spatial(self):
        for available in (False, True):
            with self.subTest(available=available), \
                    patch.dict("os.environ", dict(LIGHTYCON_HUE_STREAM_COMMISSIONED="1")), \
                    patch.object(OpenSSL, "load", return_value=CodecModel() if available else None) as load:
                model = ClipModel()
                bridge = HueBridge(model, clock=model.clock, wait=model.clock.advance)
                self.addCleanup(bridge.close)
                bridge._stream = HueEntertainment(bridge, model)
                load.assert_called_once_with()  # before any reads or Start
                adapter = HueAdapter(AdapterConfig("area", "hue", credential_owner="reference"),
                                     bridge=bridge, binding=model.binding)
                call(adapter, "refresh", "health")
                call(adapter, "refresh", "layout")
                self.assertEqual(bridge.stream_supported, available)
                self.assertEqual(adapter.capabilities().spatial, available)
                self.assertEqual(bridge._stream.provision(), available)
                result = adapter.apply_colours(frame_for(adapter), start=True,
                    context=DispatchContext(model.clock().mono + 3, lambda: True))
                self.assertEqual(result.error, None if available else "unsupported")
                self.assertEqual(model.actions, ["start"] if available else [])
                load.assert_called_once_with()

    def test_optional_identity_failures_do_not_fail_guard_or_revoke_clip_authority(self):
        for enabled in (False, True):
            for number in (1, 3):  # overlapping foreign activity vs unrelated activity
                for failure in (401, 403, 500, "invalid", "timeout", "not-paired"):
                    with self.subTest(enabled=enabled, area=number, failure=failure), \
                            patch.dict("os.environ", dict(LIGHTYCON_HUE_STREAM_COMMISSIONED="1" if enabled else "0")):
                        model = ClipModel()
                        bridge = HueBridge(model, clock=model.clock, wait=model.clock.advance)
                        self.addCleanup(bridge.close)
                        bridge._stream = HueEntertainment(bridge, model, CodecModel())
                        adapter = HueAdapter(AdapterConfig("area", "hue", credential_owner="reference"),
                                             bridge=bridge, binding=model.binding)
                        call(adapter, "refresh", "health")
                        call(adapter, "refresh", "layout")
                        generation = adapter.snapshot().generation
                        model.external(number)
                        request, attempts = model.request, []
                        def failing_identity(method, path, body=None, **kwargs):
                            if path != "/auth/v1":
                                return request(method, path, body, **kwargs)
                            attempts.append(path)
                            if failure == "timeout":
                                raise TimeoutError("synthetic identity lookup")
                            if failure == "not-paired":
                                raise AdapterError("not-paired")
                            return ClipReply(failure, {}) if type(failure) is int else ClipReply(
                                200, dict(application_id="invalid"))
                        model.request = failing_identity
                        with patch.object(bridge, "_revoke_authority", wraps=bridge._revoke_authority) as revoke:
                            areas = bridge._read_areas(model.clock().mono + 2)
                            revoke.assert_not_called()
                        self.assertEqual(len(attempts), int(enabled))
                        self.assertEqual(areas, bridge._areas)
                        self.assertTrue(bridge._paired)
                        self.assertIsNone(bridge._stream._identity)
                        self.assertEqual(bridge._guard(adapter, model.clock()), (True, number == 1))
                        self.assertEqual(adapter.truth().connection["blocked"], "syncing" if number == 1 else None)
                        if number == 3:
                            self.assertEqual(adapter.snapshot().generation, generation)
                        self.assertEqual(model.actions, [])

    def test_guard_does_not_provision_or_load_and_retains_observation_time(self):
        model = ClipModel()
        transport = HueHTTPS(load_credentials=model._load)
        transport.request = model.request
        import tempfile
        from service.adapters.hue import HueRecoveryJournal
        recovery = tempfile.TemporaryDirectory()
        self.addCleanup(recovery.cleanup)
        bridge = HueBridge(transport, clock=model.clock, wait=model.clock.advance,
                           recovery=HueRecoveryJournal(recovery.name))
        self.addCleanup(bridge.close)
        adapter = HueAdapter(AdapterConfig("area", "hue", credential_owner="reference"),
                             bridge=bridge, binding=model.binding)
        with patch.object(OpenSSL, "load", return_value=CodecModel()) as load:
            call(adapter, "refresh", "health")
            call(adapter, "refresh", "layout")
            load.assert_not_called()
            self.assertIsNone(bridge._stream._library)
            # Commission at construction, before observation, with the same
            # injected codec used by the claim tests.
            with patch.dict("os.environ", dict(LIGHTYCON_HUE_STREAM_COMMISSIONED="1")):
                bridge._stream = HueEntertainment(bridge, transport)
            load.assert_called_once_with()
            observed = model.clock().mono
            model.external()
            original = model.request
            def delayed_identity(method, path, body=None, **kwargs):
                reply = original(method, path, body, **kwargs)
                if path == "/auth/v1":
                    model.clock.advance(.75)
                return reply
            transport.request = delayed_identity
            bridge._next_rest = observed
            bridge._read_areas(observed + 2)
            self.assertEqual(bridge._guard_at, observed)
            self.assertGreaterEqual(model.clock().mono - bridge._guard_at, .75)
            load.assert_called_once_with()
            model.idle()
            transport.request = original
            call(adapter, "refresh", "health")
            result = adapter.apply_colours(frame_for(adapter), start=True,
                context=DispatchContext(model.clock().mono + 3, lambda: True))
            self.assertIsNone(result.error)
            load.assert_called_once()

    def test_auth_identity_is_extracted_from_private_header(self):
        transport, sent = self.transport()
        reply = transport.request("GET", "/auth/v1")
        self.assertEqual(reply.body, dict(application_id=IDENTITY))
        self.assertNotIn(IDENTITY, repr(reply))
        self.assertEqual(len(sent), 1)
        invalid, _ = self.transport(identity="invalid")
        self.assertIsNone(invalid.request("GET", "/auth/v1").body)

    def test_only_exact_private_stream_actions_are_allowed(self):
        transport, sent = self.transport()
        reply = transport.stream_request("PUT", ROOT + "/" + AREA, dict(action="start"), timeout=1)
        self.assertEqual(reply.status, 200)
        for method, path, body in (("PUT", ROOT + "/" + AREA, dict(action="stop")),
                ("PUT", ROOT + "/" + AREA, dict(action="start", force=True)),
                ("PUT", ROOT + "/" + AREA, dict(action="restart")),
                ("PUT", ROOT + "/not-an-id", dict(action="stop")),
                ("POST", ROOT + "/" + AREA, dict(action="start"))):
            with self.assertRaisesRegex(AdapterError, "unsupported"):
                transport.stream_request(method, path, body)
        with self.assertRaisesRegex(AdapterError, "unsupported"):
            transport.request("PUT", ROOT + "/" + AREA, dict(action="start"))
        self.assertEqual(len(sent), 1)

    def test_normal_look_lane_retains_fence_through_tls_connect(self):
        current = [True]
        transport, sent = self.transport(connect=lambda: current.__setitem__(0, False))
        bridge = HueBridge(transport)
        self.addCleanup(bridge.close)
        with self.assertRaisesRegex(AdapterError, "sync-unknown"):
            bridge._request("PUT", "/clip/v2/resource/light/" + resource_id(201),
                            body=dict(on=dict(on=False)), deadline=bridge.clock().mono + 1,
                            fence=lambda: current[0])
        self.assertEqual(sent, [])

    def test_light_put_generation_change_after_connect_is_not_sent_without_bytes(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        model = ClipModel()
        bridge = HueBridge(model, clock=model.clock, wait=model.clock.advance,
                           recovery=HueRecoveryJournal(directory.name))
        self.addCleanup(bridge.close)
        adapter = HueAdapter(AdapterConfig("area", "hue", credential_owner="reference"),
                             bridge=bridge, binding=model.binding)
        call(adapter, "refresh", "health")
        call(adapter, "refresh", "layout")
        sent, requests, generations, connections = [], [], [], []

        class Socket:
            def settimeout(self, timeout):
                pass
            def sendall(self, data):
                sent.append(data)
            def close(self):
                pass
            def fileno(self):
                return -1

        transport = HueHTTPS(load_credentials=model._load)
        request = transport.request

        def route(method, path, body=None, **kwargs):
            if method == "GET":
                return model.request(method, path, body, **kwargs)
            requests.append((method, path))
            return request(method, path, body, **kwargs)

        def connection(timeout):
            # Keep the production HTTP serialization and first-byte send hook;
            # replace only TLS establishment with an in-memory peer boundary.
            value = _BridgeHTTPSConnection("127.0.0.1", bridge_id="020000fffe000001",
                                           deadline=time.monotonic() + timeout)
            def connect():
                value.sock = value.opened_socket = Socket()
                value.abortive = True
                generations.append(adapter.snapshot().generation)
                bridge._cancel(adapter)
                generations.append(adapter.snapshot().generation)
            value.connect = connect
            connections.append(value)
            return value

        transport.request, transport._connection = route, connection
        bridge._transport = transport
        result = adapter.set_power(False,
            context=DispatchContext(model.clock().mono + 3, lambda: True))
        self.assertEqual(requests, [("PUT", "/clip/v2/resource/light/" + adapter.binding.elements[0].light)])
        self.assertEqual(generations[1], generations[0] + 1)
        self.assertEqual((result.outcome, result.error), ("not-sent", "sync-unknown"))
        self.assertTrue(all(component == "not-sent" for component in result.components))
        self.assertIsNone(result.quarantine_epoch)
        self.assertIsNone(adapter.snapshot().quarantine)
        self.assertEqual(sent, [])
        self.assertFalse(connections[0].bytes_started)
        self.assertFalse(transport._exchange.sent)

    def test_fence_is_rechecked_after_tls_connect_before_any_request_byte(self):
        current = [True]
        transport, sent = self.transport(connect=lambda: current.__setitem__(0, False))
        with self.assertRaisesRegex(AdapterError, "sync-unknown"):
            transport.stream_request("PUT", ROOT + "/" + AREA, dict(action="start"),
                timeout=1, send_fence=lambda: current[0])
        self.assertEqual(sent, [])


if __name__ == "__main__":
    unittest.main()
