"""Claim/stream recovery proof: synthetic CLIP, real journals, no LAN."""

from copy import deepcopy
from dataclasses import replace
import os
import tempfile
import unittest
from unittest.mock import patch

from service.adapters.base import AdapterConfig, DispatchContext
from service.adapters.hue import ClipReply, HueAdapter, HueBridge, HueRecoveryJournal
from fakes.hue_bridge_fake import ref
from fakes.hue_calls import call
from test_adapter_hue import frame_for
from test_adapter_hue_recovery import DeferredHTTPS
from test_hue_stream import (
    AREA, IDENTITY, ROOT, ClipModel, CodecModel, CommissionedStream, MemoryClient,
)


class ClaimRecovery(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="hue-claim-recovery-")
        self.addCleanup(self.directory.cleanup)
        os.chmod(self.directory.name, 0o700)
        self.model = ClipModel()
        self.bridges = []
        self.addCleanup(self.close)
        self.build()

    def close(self):
        for bridge in self.bridges:
            bridge.close()

    def build(self, *, production=False):
        self.transport = DeferredHTTPS(self.model) if production else self.model
        if production:
            self.transport.finish.set()
        self.bridge = HueBridge(self.transport, clock=self.model.clock, wait=self.model.clock.advance,
                                recovery=HueRecoveryJournal(self.directory.name))
        self.bridges.append(self.bridge)
        self.codec = CodecModel()
        self.stream = self.bridge._stream = CommissionedStream(self.bridge, self.transport, self.codec)
        self.adapter = HueAdapter(AdapterConfig("area", "hue"), bridge=self.bridge, binding=self.model.binding)
        call(self.adapter, "refresh", "health")
        call(self.adapter, "refresh", "layout")

    def ambiguous_claim(self):
        self.model.bad_ack = True
        result = self.adapter.apply_colours(frame_for(self.adapter), start=True,
            context=DispatchContext(self.model.clock().mono + 3, lambda: True))
        self.assertEqual(result.error, "ambiguous-command")
        self.assertEqual(self.adapter._quarantine.kinds, frozenset({"claim"}))
        self.assertEqual(self.model.actions, ["start"])
        self.assertEqual(self.codec.clients, [])
        self.model.bad_ack = False
        return result

    def wait_window(self):
        self.adapter._poll_recovery()
        due = max(self.adapter._settled_at.values()) + max(
            self.stream.RELEASE_SECONDS, self.adapter.RELAXATION_WINDOW) + self.adapter._relaxation_window()
        self.model.clock.advance(max(0, due - self.model.clock().mono))

    def reconcile(self):
        before = len(self.model.http)
        result = call(self.adapter, "reconcile")
        self.assertTrue(all(method == "GET" for method, *_ in self.model.http[before:]))
        self.assertEqual(self.model.actions, ["start"])
        self.assertEqual(self.model.commands, [])
        self.assertEqual(self.codec.clients, [])
        self.assertIsNone(self.adapter.read_frame()["frame"])
        return result

    def assert_blocked(self):
        self.reconcile()
        self.assertIsNotNone(self.adapter.snapshot().quarantine)
        self.assertTrue(self.adapter.observe().ambiguous)

    def assert_cleared(self, *, relaxation=False):
        with self.assertLogs("service.adapters.hue", level="WARNING") as logs:
            self.reconcile()
        result = "cleared by relaxation" if relaxation else "cleared by proof"
        expected = ["WARNING:service.adapters.hue:hue-quarantine-" + result]
        if relaxation:
            expected.insert(0, "WARNING:service.adapters.hue:hue-claim-quarantine-cleared by proof")
        self.assertEqual(logs.output, expected)
        self.assertIsNone(self.adapter.snapshot().quarantine)
        self.assertFalse(self.adapter.observe().ambiguous)
        self.assertEqual(self.adapter.recovery_record["result"], result)
        saved = self.bridge._recovery.load(self.adapter._recovery_key, outputs=self.adapter._output_keys)
        self.assertFalse(saved["quarantined"])
        self.assertEqual(saved["pending"], {})
        self.assertEqual(saved["diagnostic"], self.adapter.recovery_record)
        self.assertEqual(self.adapter.snapshot().reconciliation.cleared_by_relaxation, relaxation)

    def test_inactive_claim_clears_after_window_even_without_healthy_events(self):
        self.ambiguous_claim()
        self.model.idle()
        self.wait_window()
        self.assertFalse(self.bridge._events_healthy)
        self.assert_cleared()

    def test_reconcile_does_not_flush_deferred_looks(self):
        self.ambiguous_claim()
        self.model.idle()
        self.wait_window()
        with patch.object(self.bridge, "finish_releases", side_effect=AssertionError("no writes")):
            self.assert_cleared()

    def test_handshake_is_marked_until_cancelled_connection_is_disposed(self):
        observed = []
        def handshake():
            observed.append(AREA in self.stream._provisioning)
            self.stream.cancel(AREA)
        self.codec.hook = handshake
        self.adapter.apply_colours(frame_for(self.adapter), start=True,
            context=DispatchContext(self.model.clock().mono + 3, lambda: True))
        self.assertEqual(observed, [True])
        self.assertEqual(self.stream._provisioning, set())
        self.assertTrue(self.codec.clients[0].closed)
        self.assertEqual(self.codec.clients[0].frames, [])

    def test_successful_frames_do_not_retain_settlement_times(self):
        frame = frame_for(self.adapter)
        for index in range(200):
            self.model.clock.advance(self.bridge.STREAM_INTERVAL)
            result = self.adapter.apply_colours(frame, start=index == 0,
                context=DispatchContext(self.model.clock().mono + 3, lambda: True))
            self.assertIsNone(result.error)
        self.assertEqual(len(self.codec.clients[0].frames), 200)
        self.assertEqual(self.adapter._pending_work, {})
        self.assertEqual(self.adapter._settled_at, {})

    def assert_stream_settled(self, **options):
        result = self.adapter.apply_colours(frame_for(self.adapter), start=True,
            context=DispatchContext(self.model.clock().mono + 3, lambda: True))
        self.assertIsNone(result.error)
        self.model.clock.advance(self.bridge.STREAM_INTERVAL)
        with patch.object(self.stream, "send", **options):
            result = self.adapter.apply_colours(frame_for(self.adapter),
                context=DispatchContext(self.model.clock().mono + 3, lambda: True))
        self.assertEqual(result.error, "ambiguous-command")
        self.assertEqual(self.adapter._quarantine.kinds, frozenset({"stream"}))
        dispatch = self.adapter._write_serial
        self.assertEqual(self.adapter._settled_at, {dispatch: self.model.clock().mono})
        self.assertEqual(self.adapter._active_writes, set())
        saved = self.bridge._recovery.load(self.adapter._recovery_key, outputs=self.adapter._output_keys)
        self.assertTrue(saved["pending"][str(dispatch)]["closed"])

    def test_stream_error_retains_its_settlement_time(self):
        self.assert_stream_settled(side_effect=TimeoutError("synthetic"))

    def test_stream_false_result_retains_its_settlement_time(self):
        self.assert_stream_settled(return_value=False)

    def test_stream_unknown_result_retains_its_settlement_time(self):
        self.assert_stream_settled(return_value=None)

    def test_retirement_removes_settlement_time(self):
        dispatch = self.adapter._write_started(kind="stream")
        self.adapter._settled_at[dispatch] = self.model.clock().mono
        self.adapter._write_finished(dispatch)
        self.adapter._retire(dispatch)
        self.assertEqual(self.adapter._pending_work, {})
        self.assertEqual(self.adapter._settled_at, {})

    def test_foreign_owner_clears_claim_but_remains_syncing(self):
        self.ambiguous_claim()
        self.model.external()
        self.wait_window()
        self.assert_cleared()
        self.assertEqual(self.adapter.truth().connection["blocked"], "syncing")

    def test_own_identity_active_without_local_lease_never_clears(self):
        self.ambiguous_claim()
        self.assertNotIn(AREA, self.stream._claimed)
        self.wait_window()
        self.model.clock.advance(86400)
        self.assert_blocked()

    def test_window_is_release_or_class_window_plus_backoff(self):
        self.ambiguous_claim()
        self.model.idle()
        self.adapter.RELAXATION_WINDOW = 20
        self.adapter._suspicion_k = 1  # 40 s relaxation backoff
        self.wait_window()
        self.model.clock.mono -= 1
        self.assert_blocked()
        self.model.clock.advance(1)
        self.assert_cleared()

    def test_backoff_origin_must_also_have_elapsed(self):
        self.ambiguous_claim()
        self.model.idle()
        self.wait_window()
        self.adapter._backoff_started = self.model.clock().mono
        self.assert_blocked()
        self.model.clock.advance(self.adapter._relaxation_window())
        self.assert_cleared()

    def test_reads_started_before_window_cannot_clear_when_they_cross_it(self):
        self.ambiguous_claim()
        self.model.idle()
        self.wait_window()
        self.model.clock.mono -= .01
        self.assert_blocked()
        self.assert_cleared()

    def test_unsettled_dispatch_never_clears(self):
        self.ambiguous_claim()
        self.model.idle()
        self.adapter._settled_at.clear()
        self.model.clock.advance(86400)
        self.assert_blocked()

    def test_missing_auth_identity_never_clears_inactive_or_foreign(self):
        for foreign in (False, True):
            with self.subTest(foreign=foreign):
                if not self.model.actions:
                    self.ambiguous_claim()
                    self.wait_window()
                self.model.external() if foreign else self.model.idle()
                self.stream._identity = None
                request = self.model.request
                def missing(method, path, body=None, **kwargs):
                    if path == "/auth/v1":
                        return ClipReply(200, {})
                    return request(method, path, body, **kwargs)
                with patch.object(self.model, "request", side_effect=missing):
                    self.assert_blocked()

    def test_unknown_active_streamer_never_counts_as_foreign(self):
        self.ambiguous_claim()
        self.wait_window()
        for streamer in (None, {}, ref("light", 701), dict(rid="invalid", rtype="auth_v1")):
            with self.subTest(streamer=streamer):
                self.model.area().update(status="active", active_streamer=streamer)
                self.assert_blocked()

    def test_cached_identity_does_not_hide_auth_failure_or_key_rotation(self):
        self.ambiguous_claim()
        self.model.idle()
        self.wait_window()
        for reply in (ClipReply(503, {}), ClipReply(200, {}),
                      ClipReply(200, dict(application_id=ref("auth_v1", 702)["rid"]))):
            with self.subTest(reply=reply):
                request = self.model.request
                def auth(method, path, body=None, **kwargs):
                    if path == "/auth/v1":
                        return reply
                    return request(method, path, body, **kwargs)
                with patch.object(self.model, "request", side_effect=auth):
                    self.assert_blocked()
        self.assert_cleared()

    def test_auth_failure_cannot_be_hidden_by_a_same_pass_retry(self):
        self.ambiguous_claim()
        self.wait_window()
        self.model.external()
        self.stream._identity = None
        request = self.model.request
        attempts = []
        def auth(method, path, body=None, **kwargs):
            if path == "/auth/v1":
                attempts.append(path)
                if len(attempts) == 1:
                    return ClipReply(503, {})
            return request(method, path, body, **kwargs)
        with patch.object(self.model, "request", side_effect=auth):
            self.assert_blocked()
        self.assertEqual(len(attempts), 1)
        self.assert_cleared()

    def test_collection_or_light_read_failure_never_clears_cached_inactive(self):
        self.ambiguous_claim()
        self.model.idle()
        call(self.adapter, "refresh", "current")
        self.wait_window()
        for failed in (ROOT, "/clip/v2/resource/light"):
            with self.subTest(path=failed):
                self.bridge._events_healthy = True
                request = self.model.request
                def failure(method, path, body=None, **kwargs):
                    if path == failed:
                        return ClipReply(503, {})
                    return request(method, path, body, **kwargs)
                with patch.object(self.model, "request", side_effect=failure):
                    self.assert_blocked()
        self.assert_cleared()

    def test_429_or_timeout_area_read_with_fresh_cached_guard_never_clears(self):
        for reply in (ClipReply(429, {}), "timeout"):
            with self.subTest(reply=reply):
                if not self.model.actions:
                    self.ambiguous_claim()
                    self.model.idle()
                    self.wait_window()
                call(self.adapter, "refresh", "health")  # fresh cached inactive guard
                self.assertIsNotNone(self.bridge._guard_at)
                request = self.model.request
                def failure(method, path, body=None, **kwargs):
                    if path == ROOT:
                        if reply == "timeout":
                            self.model.clock.advance(2.5)
                            raise TimeoutError("synthetic")
                        return reply
                    return request(method, path, body, **kwargs)
                with patch.object(self.model, "request", side_effect=failure):
                    self.assert_blocked()
                self.bridge._backoff_until = 0
        self.model.clock.advance(1)
        self.assert_cleared()

    def test_guard_epoch_change_during_light_read_never_clears(self):
        self.ambiguous_claim()
        self.model.idle()
        self.wait_window()
        def loss(method, path, body):
            if path == "/clip/v2/resource/light":
                self.bridge.event_lost()
        self.model.hook = loss
        self.assert_blocked()
        self.model.hook = None
        self.assert_cleared()

    def test_open_or_provisioning_session_blocks_this_pass(self):
        self.ambiguous_claim()
        self.model.idle()
        self.wait_window()
        self.stream._sessions[AREA] = MemoryClient()
        self.assert_blocked()  # observation may close it; it cannot clear this pass
        self.stream._provisioning.add(AREA)
        self.assert_blocked()
        self.stream._provisioning.clear()
        self.assert_cleared()

    def test_provisioning_started_during_read_is_rechecked(self):
        self.ambiguous_claim()
        self.model.idle()
        self.wait_window()
        def provisioning(method, path, body):
            if path == "/clip/v2/resource/light":
                self.stream._provisioning.add(AREA)
        self.model.hook = provisioning
        self.assert_blocked()
        self.model.hook = None
        self.stream._provisioning.clear()
        self.assert_cleared()

    def test_bad_recovery_or_active_write_or_obsolete_binding_blocks(self):
        self.ambiguous_claim()
        self.model.idle()
        self.wait_window()
        self.adapter._recovery_bad = True
        self.assert_blocked()
        self.adapter._recovery_bad = False
        self.adapter._active_writes.add(99)
        self.assert_blocked()
        self.adapter._active_writes.clear()
        with patch.object(self.adapter, "_is_binding_current", return_value=False):
            self.assert_blocked()
        self.assert_cleared()

    def mixed(self):
        self.ambiguous_claim()
        self.model.idle()
        dispatch = self.adapter._write_started(kind="light", element=self.adapter.binding.elements[0].light,
                                                fields=dict(on=dict(on=False)))
        self.bridge._cancel(self.adapter, ambiguous=True, fields={"on"})
        self.adapter._write_finished(dispatch)
        self.adapter._settled_at[dispatch] = self.model.clock().mono
        self.assertEqual(self.adapter._quarantine.kinds, frozenset({"light", "claim"}))
        self.wait_window()

    def test_mixed_requires_light_proof_or_relaxation_and_all_dispatches_settled(self):
        self.mixed()
        self.model.ordering_proven = False
        self.model.external()  # foreign ownership prevents light relaxation
        self.assert_blocked()
        self.model.idle()
        self.assert_cleared(relaxation=True)
        self.assertEqual(len(self.adapter._monitors), 1)

    def test_mixed_with_light_ordering_proof_can_clear_foreign_owner(self):
        self.mixed()
        self.model.external()
        self.assert_cleared()

    def test_mixed_cannot_borrow_light_ordering_for_an_unsettled_claim(self):
        self.mixed()
        claim = next(int(d) for d, work in self.adapter._pending_work.items() if work["kind"] == "claim")
        self.adapter._settled_at.pop(claim)
        self.model.clock.advance(86400)
        self.assert_blocked()

    def test_stream_kind_uses_same_proof(self):
        self.ambiguous_claim()
        dispatch = next(iter(self.adapter._pending_work))
        self.adapter._pending_work[dispatch]["kind"] = "stream"
        self.adapter._quarantine = replace(self.adapter._quarantine, kinds=frozenset({"stream"}))
        self.model.idle()
        self.wait_window()
        self.assert_cleared()

    def test_production_start_ledger_restart_and_clearance_persist(self):
        self.bridge.close()
        self.build(production=True)
        self.ambiguous_claim()
        saved = self.bridge._recovery.load(self.adapter._recovery_key, outputs=self.adapter._output_keys)
        self.assertTrue(saved["quarantined"])
        self.assertEqual(saved["pending"], {"1": dict(kind="claim", fields={}, element=None)})
        self.assertIn(1, self.adapter._exchanges)
        self.bridge.close()
        self.model.clock.mono = 0
        self.model.idle()
        self.build(production=True)
        self.assertFalse(self.adapter._recovery_bad)
        self.assertEqual(self.adapter._settled_at, {1: self.bridge._started_at})
        self.assertEqual(self.stream._identity, None)
        self.assert_blocked()
        self.wait_window()
        self.assert_cleared()
        self.assertEqual(self.stream._identity, IDENTITY)
        diagnostic = deepcopy(self.adapter.recovery_record)
        self.bridge.close()
        self.build(production=True)
        self.assertIsNone(self.adapter.snapshot().quarantine)
        self.assertEqual(self.adapter.recovery_record, diagnostic)

    def test_production_unclassified_start_reply_can_settle_without_restart(self):
        self.bridge.close()
        self.build(production=True)
        self.ambiguous_claim()
        self.model.idle()
        self.assert_blocked()
        self.model.clock.advance(max(self.adapter._drain_until.values()) - self.model.clock().mono)
        self.adapter._poll_recovery()
        self.assertEqual(set(self.adapter._settled_at), {1})
        self.assert_blocked()
        self.wait_window()
        self.assert_cleared()


if __name__ == "__main__":
    unittest.main()
