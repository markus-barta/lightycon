"""WLED v2 boundary regressions, without historical result unwrap helpers."""

from copy import deepcopy
from dataclasses import replace
import unittest
from unittest.mock import patch

from service.adapters.base import (
    Adapter, ColourFrame, DispatchContext, DispatchResult, PlaySettings, Sample, public_times, revision,
)
from fakes.wled_fake import WledFake
from test_adapter_interface import _call


class WledInterfaceV2Tests(unittest.TestCase):
    def setUp(self):
        self.fake = WledFake()
        self.adapter = self.fake.adapter()
        self.assertIsInstance(self.adapter, Adapter)
        self.assertEqual(_call(self.adapter, "refresh", "health").outcome, "accepted")

    def frame(self):
        self.assertEqual(_call(self.adapter, "refresh", "layout").outcome, "accepted")
        layout = self.adapter.read_layout()
        return ColourFrame(0, PlaySettings(), tuple(Sample(p["id"], dict(ct=370))
                           for p in layout.path["points"]), layout.revision)

    def test_all_io_mutators_require_receipt_context_without_cache_changes(self):
        frame = self.frame()
        before, requests = self.adapter.snapshot(), list(self.fake.requests)
        for action in (lambda: self.adapter.refresh("health"),
                       lambda: self.adapter.apply_colours(frame),
                       lambda: self.adapter.play_effect("wled:1", PlaySettings()),
                       lambda: self.adapter.set_power(False), self.adapter.pairing_start,
                       lambda: self.adapter.reconcile(epoch=1),
                       lambda: self.adapter.publish_frame({})):
            result = action()
            self.assertIsInstance(result, DispatchResult)
            self.assertEqual((result.outcome, result.error), ("not-sent", "deadline-exceeded"))
        self.assertEqual(self.adapter.snapshot(), before)
        self.assertEqual(self.fake.requests, requests)

    def test_invalid_or_expired_context_and_skipped_refresh_preserve_caches(self):
        before, requests = self.adapter.snapshot(), list(self.fake.requests)
        for context in (DispatchContext(float("nan"), lambda: True),
                        DispatchContext(self.fake.clock().mono, lambda: True),
                        DispatchContext(self.fake.clock().mono + 3, lambda: "unverified")):
            result = self.adapter.refresh("health", force=True, context=context)
            self.assertEqual((result.outcome, result.error), ("not-sent", "deadline-exceeded"))
        context = DispatchContext.from_receipt(self.fake.clock(), lambda: True)
        self.fake.clock.advance(2.5)
        self.adapter.transport._next_http = context.deadline
        result = self.adapter.refresh("health", force=True, context=context)
        self.assertEqual((result.outcome, result.error), ("not-sent", "deadline-exceeded"))
        self.assertEqual(self.adapter.snapshot(), before)
        self.assertEqual(self.fake.requests, requests)

    def test_context_is_reused_through_reads_and_write_after_queue_delay(self):
        context = DispatchContext.from_receipt(self.fake.clock(), lambda: True)
        self.fake.clock.advance(1.25)
        request, observed = self.adapter.transport._request, []
        def capture(method, path, body=None, *, deadline, is_current):
            observed.append(deadline)
            return request(method, path, body, deadline=deadline, is_current=is_current)
        self.adapter.transport._request = capture
        result = self.adapter.set_power(False, context=context)
        self.assertEqual((result.outcome, result.error), ("accepted", None))
        self.assertEqual(observed, [context.deadline, context.deadline])

    def test_stop_cancels_before_missing_context_but_listed_only_stays_inert(self):
        generation = self.adapter.snapshot().generation
        result = self.adapter.set_power(False, stop=True)
        self.assertEqual((result.outcome, result.error, result.cancelled),
                         ("not-sent", "deadline-exceeded", True))
        self.assertGreater(self.adapter.snapshot().generation, generation)
        listed = self.fake.adapter(listed_only=True)
        before = listed.snapshot()
        for result in (listed.set_power(False, stop=True), listed.cancel(), listed.clear_frame(),
                       listed.configure_connection(mode="direct", fallback=False)):
            self.assertEqual((result.outcome, result.error, result.cancelled),
                             ("not-sent", "listed-only", False))
        self.assertEqual(listed.snapshot(), before)

    def test_controller_fence_after_ack_preserves_acceptance_and_cancels_locally(self):
        frame = self.frame()
        current = [True]
        def changed(method, path, body):
            if method == "POST":
                current[0] = False
        self.fake.hook = changed
        generation = self.adapter.snapshot().generation
        result = self.adapter.apply_colours(frame, context=DispatchContext(
            self.fake.clock().mono + 3, lambda: current[0]))
        self.assertEqual((result.outcome, result.error, result.cancelled, result.components, result.frame),
                         ("accepted", "deadline-exceeded", True, ("accepted",), None))
        snapshot = self.adapter.snapshot()
        self.assertGreater(snapshot.generation, generation)
        self.assertIsNone(snapshot.quarantine)
        self.assertEqual(snapshot.dispatches[-1].outcome, "accepted")
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_fenced_preparation_returns_known_partial_with_unsent_remainder(self):
        self.fake.state["on"] = False
        _call(self.adapter, "refresh", "health", force=True)
        frame = self.frame()
        current = [True]
        def supersede(method, path, body):
            if method == "POST":
                current[0] = False
        self.fake.hook = supersede
        result = self.adapter.apply_colours(frame, context=DispatchContext(
            self.fake.clock().mono + 3, lambda: current[0]))
        self.assertEqual((result.outcome, result.error, result.cancelled, result.components),
                         ("known-partial", "deadline-exceeded", True, ("accepted", "not-sent")))
        self.assertIsNone(result.frame)
        self.assertIsNone(self.adapter.snapshot().quarantine)
        self.assertEqual(len([r for r in self.fake.requests if r[1] == "POST"]), 1)

    def test_frame_remap_is_pure_detached_and_only_changes_program(self):
        original = _call(self.adapter, "apply_colours", self.frame()).frame
        self.assertIsNotNone(original)
        candidate = deepcopy(original)
        candidate["sent"]["program"] = "rainbow"
        sent = {key: value for key, value in candidate["sent"].items() if key != "frame"}
        candidate["sent"]["frame"] = revision(dict(sent=sent, samples=candidate["samples"]))
        before = list(self.fake.requests)
        result = _call(self.adapter, "publish_frame", candidate)
        self.assertEqual((result.outcome, result.error, result.frame), ("accepted", None, candidate))
        result.frame["samples"].clear()
        self.assertTrue(self.adapter.read_frame()["frame"]["samples"])
        modified = deepcopy(candidate)
        modified["samples"][0]["colour"] = dict(ct=400)
        self.assertEqual(_call(self.adapter, "publish_frame", modified).error, "bad-request")
        self.adapter.clear_frame()
        self.assertEqual(_call(self.adapter, "publish_frame", candidate).error, "bad-request")
        self.assertEqual(self.fake.requests, before)

    def test_connection_precheck_and_commit_are_pure_and_preserve_caches(self):
        self.frame()
        _call(self.adapter, "refresh", "effect-list")
        layout, effects = self.adapter.read_layout(), self.adapter.read_effects()
        before = list(self.fake.requests)
        self.assertTrue(self.adapter.verified_direct)
        self.assertIsNone(self.adapter.connection_refusal(mode="direct", fallback=False))
        self.assertEqual(self.adapter.configure_connection(mode="direct", fallback=False).outcome, "accepted")
        for mode, fallback, word in (("home-assistant", False, "ha-unbound"),
                                     ("direct", True, "ha-unbound"), ("invalid", False, "bad-request"),
                                     ("direct", 1, "bad-request")):
            self.assertEqual(self.adapter.connection_refusal(mode=mode, fallback=fallback), word)
            result = self.adapter.configure_connection(mode=mode, fallback=fallback)
            self.assertEqual((result.outcome, result.error), ("not-sent", word))
        self.assertEqual((self.adapter.read_layout(), self.adapter.read_effects()), (layout, effects))
        self.assertEqual(self.fake.requests, before)

    def test_canonical_public_time_is_used_for_receipt_and_digest(self):
        frame = self.frame()
        self.fake.clock.advance(.5)  # make the write slot due before pinning wall time
        self.fake.clock.wall = 1000.12345
        result = _call(self.adapter, "apply_colours", frame)
        self.assertEqual(result.outcome, "accepted")
        wire = public_times(result.frame)
        self.assertEqual(wire["sent"]["at"], 1000.1234)
        digest = wire["sent"].pop("frame")
        self.assertEqual(digest, revision(wire))

    def test_reconciliation_snapshot_is_detached_epoch_scoped_and_has_no_pixels(self):
        self.fake.fault = "timeout-after-write"
        result = _call(self.adapter, "apply_colours", self.frame())
        quarantine = self.adapter.snapshot().quarantine
        self.assertEqual((result.outcome, result.quarantine_epoch), ("uncertain", quarantine.epoch))
        self.fake.fault = None
        before = list(self.fake.requests)
        result = _call(self.adapter, "reconcile", epoch=quarantine.epoch + 1)
        self.assertEqual((result.outcome, result.error), ("not-sent", "ambiguous-command"))
        self.assertEqual(self.fake.requests, before)
        self.assertEqual(_call(self.adapter, "reconcile", epoch=quarantine.epoch).outcome, "accepted")
        snapshot = self.adapter.snapshot()
        self.assertTrue(snapshot.reconciliation.qualifies(quarantine))
        self.assertFalse(snapshot.reconciliation.qualifies(replace(quarantine, epoch=quarantine.epoch + 1)))
        self.assertNotIn("i", snapshot.reconciliation.state["seg"][0])
        self.assertNotIn("pixels", snapshot.reconciliation.state)
        snapshot.reconciliation.state["seg"].clear()
        self.assertTrue(self.adapter.snapshot().reconciliation.state["seg"])
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_uncertain_write_preserves_truth_precedence_and_quarantine(self):
        for known, external, word in ((True, True, "syncing"), (False, False, "sync-unknown"),
                                      (False, True, "syncing"), (True, False, "ambiguous-command")):
            with self.subTest(known=known, external=external):
                fake = WledFake()
                adapter = fake.adapter()
                _call(adapter, "refresh", "health")
                _call(adapter, "refresh", "layout")
                layout = adapter.read_layout()
                frame = ColourFrame(0, PlaySettings(), tuple(Sample(p["id"], dict(ct=370))
                                    for p in layout.path["points"]), layout.revision)
                def observe_during_write(method, path, body):
                    if method == "POST":
                        info = dict(deepcopy(fake.info), live=external)
                        with adapter._snapshot_lock:
                            adapter._commit_snapshot(info, deepcopy(fake.state), fake.clock())
                            if not known:
                                adapter._read_failed("health")
                fake.hook = observe_during_write
                fake.fault = "timeout-after-write"
                result = _call(adapter, "apply_colours", frame)
                snapshot = adapter.snapshot()
                self.assertEqual(adapter.truth().connection["blocked"], word)
                self.assertEqual((result.outcome, result.error, result.cancelled, result.components, result.frame),
                                 ("uncertain", word, True, ("uncertain",), None))
                self.assertGreater(result.quarantine_epoch, 0)
                self.assertEqual(result.quarantine_epoch, snapshot.quarantine.epoch)
                self.assertTrue(snapshot.observation.ambiguous)
                self.assertEqual(tuple(r.outcome for r in snapshot.dispatches), ("uncertain",))
                self.assertIsNone(adapter.read_frame()["frame"])
                self.assertEqual(len([r for r in fake.requests if r[1] == "POST"]), 1)
                before = list(fake.requests)
                self.assertEqual(_call(adapter, "set_power", False).error, word)
                self.assertEqual(fake.requests, before)
                self.assertEqual(adapter.snapshot().quarantine, snapshot.quarantine)

    def test_local_publication_fault_after_ack_does_not_lose_acceptance(self):
        frame = self.frame()
        publish = self.adapter._publish
        calls = []
        def fail_completion(*args, **kwargs):
            calls.append(None)
            if len(calls) == 2:
                raise RuntimeError("synthetic untrusted publication detail")
            return publish(*args, **kwargs)
        with patch.object(self.adapter, "_publish", side_effect=fail_completion):
            result = _call(self.adapter, "apply_colours", frame)
        self.assertEqual((result.outcome, result.error, result.cancelled, result.frame),
                         ("accepted", "internal", True, None))
        self.assertNotIn("untrusted", repr(result))
        self.assertIsNone(self.adapter.snapshot().quarantine)


if __name__ == "__main__":
    unittest.main()
