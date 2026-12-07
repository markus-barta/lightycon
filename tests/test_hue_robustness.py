"""Custody contention and revoked-key recovery using only the Hue fake."""

from copy import deepcopy
from dataclasses import asdict
import json
import threading
import unittest
from unittest.mock import patch

from service import v3_runtime as v3
from service.adapters import hue
from fakes.hue_bridge_fake import HueTLSFake
from test_hue_binding_readout import HueFixture


CONNECT = hue._BridgeHTTPSConnection.connect
REQUEST = hue.HueHTTPS.request


class HueRobustnessTests(HueFixture, unittest.TestCase):
    def shared(self):
        binding = self.model.add_disjoint_area()
        row = deepcopy(self.row)
        row.update(id="area-two", physical_outputs=["other-output"])
        row["options"]["binding"] = json.loads(json.dumps(asdict(binding)))
        self.files.value["lights"].append(row)
        runtime = self.runtime()
        bridge = self.pair(runtime).bridge
        bound = runtime.registry.get("area-two").adapter
        self.assertIsNone(bound.refresh("health", context=self.context()).error)
        return runtime, bridge, bound

    def drive(self, runtime, seconds):
        for _ in range(int(seconds * 2)):
            runtime.scheduler.work("area")
            self.clock.advance(.5)

    def test_busy_key_is_retryable_and_does_not_revoke_bound_output(self):
        runtime, bridge, bound = self.shared()
        with patch.object(bridge, "_revoke_authority", wraps=bridge._revoke_authority) as revoke, \
                patch.object(bridge, "_cancel_all", wraps=bridge._cancel_all) as cancel:
            with bridge._store._lock:
                with self.assertRaises(hue.AdapterError) as error:
                    bridge._transport._key()
                self.assertEqual(error.exception.word, "deadline-exceeded")
                self.assertEqual(bound.refresh("health", context=self.context()).error, "deadline-exceeded")
            self.assertIsNone(bound.refresh("health", context=self.context()).error)
        revoke.assert_not_called()
        cancel.assert_not_called()
        self.assertTrue(bridge.direct_paired)
        self.assertEqual(bound.truth().state, "ready")

    def restart_busy_validation(self, *, threaded):
        runtime = self.runtime()
        self.pair(runtime)
        runtime.close()
        runtime = self.runtime()
        bridge = runtime.registry.get("area").adapter.bridge
        with bridge._store._lock:
            if threaded:
                worker = threading.Thread(target=runtime.scheduler.work, args=("area",), daemon=True)
                worker.start()
                worker.join(3)
                self.assertFalse(worker.is_alive(), "restart validation stalled")
            else:
                runtime.scheduler.work("area")
            self.assertNotIn(bridge, runtime.scheduler.hue_authority)
            self.assertFalse(bridge.direct_paired)
        self.drive(runtime, 30)
        self.assertTrue(bridge.direct_paired)
        self.assertTrue(runtime.scheduler.hue_authority[bridge][1])
        self.assertEqual(runtime.scheduler.errors, 0)
        self.assertEqual({s for lid, s in runtime.scheduler.last_attempt}, {"health", "pairing"})

    def test_busy_restart_validation_never_caches_negative(self):
        self.restart_busy_validation(threaded=False)

    def test_threaded_busy_restart_validation_never_caches_negative(self):
        self.restart_busy_validation(threaded=True)

    def event_contention(self, *, threaded):
        self.row["endpoint"]["port"] = 443  # exact loopback endpoint admitted by HueTLSFake
        runtime, bridge, bound = self.shared()
        job = next(iter(runtime.hue_jobs.values()))
        completed = threading.Event()
        pump = bridge.pump_events
        load = bridge._store.load
        lanes = []

        def loaded():
            lanes.append(bridge._io_lock.locked())
            return load()

        def one_cycle(**kwargs):
            try:
                return pump(**kwargs)
            finally:
                job.stop.set()
                completed.set()

        with HueTLSFake() as tls:
            tls.content_type = "text/event-stream"
            tls.payload = b'id: contention-recovered\ndata: [{"type":"update","data":[]}]\n\n'
            bridge._transport._context = tls.context
            tls.attach(bridge._transport)
            with patch.object(bridge, "event_lost", wraps=bridge.event_lost) as lost, \
                    patch.object(bridge, "_revoke_authority", wraps=bridge._revoke_authority) as revoke, \
                    patch.object(bridge._store, "load", side_effect=loaded), \
                    patch.object(hue._BridgeHTTPSConnection, "connect", CONNECT), \
                    patch.object(v3.LOGGER, "warning") as warning:
                with bridge._store._lock:
                    if threaded:
                        with patch.object(bridge, "pump_events", side_effect=one_cycle):
                            job.start()
                            self.assertTrue(completed.wait(3), "event worker stalled")
                            job.thread.join(3)
                            self.assertFalse(job.thread.is_alive(), "event worker failed to stop")
                    else:
                        pump(limit=1)
                    self.assertTrue(bridge.direct_paired)
                    revoke.assert_not_called()
                    lost.assert_not_called()
                pump(limit=1)
                self.assertEqual(bridge._last_event, "contention-recovered")
                self.assertTrue(lanes and all(lanes), "event key read escaped request lane")
                warning.assert_not_called()
        if threaded:
            job.close()
        self.assertTrue(bridge.direct_paired)
        self.assertEqual(bound.truth().state, "ready")
        self.assertEqual(self.model.commands, [])
        self.assertEqual(self.model.frames, [])

    def test_busy_event_connect_retries_without_cancelling_output(self):
        self.event_contention(threaded=False)

    def test_threaded_event_worker_retries_busy_custody_without_revoking(self):
        self.event_contention(threaded=True)

    def test_pairing_post_never_loads_revoked_or_busy_authority(self):
        self.row["endpoint"]["port"] = 443
        runtime = self.runtime()
        bridge = runtime.registry.get("area").adapter.bridge
        with HueTLSFake() as tls:
            tls.payload = b'[{"error":{"type":101}}]'
            bridge._transport._context = tls.context
            tls.attach(bridge._transport)
            with patch.object(bridge._transport, "_load", side_effect=AssertionError("old authority read")) as load, \
                    patch.object(hue._BridgeHTTPSConnection, "connect", CONNECT):
                reply = REQUEST(bridge._transport, "POST", "/api", body={
                    "devicetype": "lightycon#local", "generateclientkey": True})
            self.assertEqual(reply.status, 200)
            self.assertEqual(reply.body, [{"error": {"type": 101}}])
            load.assert_not_called()

    def repair(self, *, bound, threaded=False, expire=False):
        if bound:
            self.row["options"]["binding"] = json.loads(json.dumps(asdict(self.model.binding)))
        runtime = self.runtime()
        adapter = self.pair(runtime)
        bridge = adapter.bridge
        # Populate the bridge-only restart cache as well as validated health.
        runtime.close()
        runtime = self.runtime()
        adapter = runtime.registry.get("area").adapter
        bridge = adapter.bridge
        self.drive(runtime, 30)
        self.model._synthetic_app = "synthetic-rotated"
        self.model.button = False
        self.drive(runtime, 30)
        self.assertFalse(adapter.pairing_status())
        self.assertEqual(self.post(runtime, "/api/pairing/start")[0], 202)
        job = bridge._job
        first = self.clock.now
        self.assertEqual(job.deadline, first + 30)
        result = []

        def stale_health():
            result.append(adapter.refresh("health", context=self.context()).error)

        if threaded:
            worker = threading.Thread(target=stale_health, daemon=True)
            worker.start()
            worker.join(3)
            self.assertFalse(worker.is_alive(), "revocation worker stalled")
        else:
            stale_health()
        self.assertEqual(result, ["not-paired"])
        self.assertIs(bridge._job, job)
        self.assertEqual(self.post(runtime, "/api/pairing/start")[0], 202)
        self.assertIs(bridge._job, job)
        self.assertFalse(bridge.poll_pairing())  # link button still released
        polls = len([c for c in self.model.calls if c.kind == "pair"])
        self.clock.advance(1)
        self.assertFalse(bridge.poll_pairing())
        self.assertEqual(len([c for c in self.model.calls if c.kind == "pair"]), polls)
        self.model.button = True
        if expire:
            self.clock.advance(job.deadline - self.clock.now)
            self.assertFalse(bridge.poll_pairing())
            self.assertIsNone(bridge._job)
            self.assertFalse(bridge.direct_paired)
            self.assertEqual(self.post(runtime, "/api/pairing/start")[0], 202)
            self.assertEqual(bridge._job.deadline, self.clock.now + 30)
        # Let the real scheduler pick pairing, including a bridge-only row
        # with an unchanged cached key that the bridge has already rejected.
        if threaded:
            worker = threading.Thread(target=self.drive, args=(runtime, 10), daemon=True)
            worker.start()
            worker.join(3)
            self.assertFalse(worker.is_alive(), "pairing scheduler stalled")
        else:
            self.drive(runtime, 10)
        self.assertTrue(adapter.pairing_status())
        self.assertIsNone(bridge._job)
        pairs = [c.at for c in self.model.calls if c.kind == "pair" and c.at >= first]
        self.assertGreaterEqual(len(pairs), 2)
        self.assertTrue(all(b - a >= 2 for a, b in zip(pairs, pairs[1:])))
        self.assertEqual(self.post(runtime, "/api/pairing/start")[0], 200)
        self.assertEqual(bridge._transport._key(), self.model._synthetic_app)
        self.assertEqual(self.model.commands, [])
        self.assertEqual(self.model.frames, [])

    def test_bridge_only_repairs_after_401_with_unchanged_cached_file(self):
        self.repair(bound=False)

    def test_bound_repairs_after_401(self):
        self.repair(bound=True)

    def test_threaded_bridge_only_repairs_after_401(self):
        self.repair(bound=False, threaded=True)

    def test_threaded_bound_repairs_after_401(self):
        self.repair(bound=True, threaded=True)

    def test_repair_after_revocation_keeps_absolute_expiry(self):
        self.repair(bound=False, expire=True)


if __name__ == "__main__":
    unittest.main()
