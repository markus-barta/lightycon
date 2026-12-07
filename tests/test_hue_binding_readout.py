"""Bridge-only pairing and private readout through the actual Hue runtime seam.

Every transport request is intercepted by HueBridgeFake. No real bridge or
network socket is used; authority values are synthetic and never diagnostic.
"""

import argparse
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import asdict
import io
import json
import logging
import os
from pathlib import Path
import stat
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from service import farbspiel, v3_runtime as v3
from service.adapters import hue
from service.adapters.base import DispatchContext
from fakes.hue_bridge_fake import HueBridgeFake, HueTLSFake
from test_v3_runtime import Clock, Files, light
from test_v3_runtime_http import memory_request


class HueFixture:
    def setUp(self):
        self.files, self.clock = Files(), Clock()
        self.addCleanup(self.files.close)
        self.model = HueBridgeFake(self.clock, authorized=False)
        self.recovery = self.files.root / "recovery"
        self.recovery.mkdir(mode=0o700)
        self.row = light("area", "hue", index=2)
        self.row.update(devices=[dict(mac=HueTLSFake.bridge_mac)], options=dict(
            bridge_id=HueTLSFake.bridge_id, bridge_mac=HueTLSFake.bridge_mac,
            recovery_directory=str(self.recovery)))
        pendant = light(listed=True)
        pendant["devices"][0] = dict(mac="02:00:00:00:10:01")
        self.files.value["lights"] = [pendant, self.row]
        self.requests = []
        def request(transport, method, path, body=None, *, timeout=2, application_key=None, **kwargs):
            self.requests.append((method, path))
            if method != "POST" and application_key is None:
                application_key = transport._key()
                if application_key is None:
                    raise hue.AdapterError("not-paired")
            return self.model.request(method, path, body, timeout=timeout, application_key=application_key)
        self.addCleanup(patch.stopall)
        patch.object(hue.HueHTTPS, "request", request).start()
        patch.object(hue._BridgeHTTPSConnection, "connect", side_effect=AssertionError("network forbidden")).start()
        self.counter = 0

    def runtime(self):
        runtime = v3.Runtime(self.files.config(), producer=farbspiel, clock=self.clock)
        self.addCleanup(runtime.close)
        runtime.registry.get("area").adapter.bridge._wait = self.clock.advance
        return runtime

    def post(self, runtime, path, **value):
        self.counter += 1
        raw = memory_request(farbspiel, SimpleNamespace(v3_runtime=runtime), "POST", path,
                             dict(contract_version=3, light="area", **value), operation=self.counter)
        head, body = raw.split(b"\r\n\r\n", 1)
        return int(head.split()[1]), json.loads(body)

    def context(self):
        return DispatchContext(self.clock().mono + 3, lambda: True)

    def pair(self, runtime):
        adapter = runtime.registry.get("area").adapter
        self.assertEqual(self.post(runtime, "/api/pairing/start"), (202, dict(contract_version=3, paired=False)))
        self.model.button = True
        self.assertTrue(adapter.bridge.poll_pairing())
        return adapter


class BridgeOnlyTests(HueFixture, unittest.TestCase):
    def test_absent_binding_is_pairable_and_never_enrolls_outputs(self):
        runtime = self.runtime()
        adapter = runtime.registry.get("area").adapter
        self.assertEqual(adapter.truth().state, "unpaired")
        self.assertEqual(adapter.truth().connection["blocked"], "not-paired")
        self.assertFalse(adapter.truth().paired)
        self.assertEqual(adapter.capabilities().pairing, "link-button")
        self.assertEqual(adapter.bridge._adapters, [])
        self.assertEqual(self.requests, [])
        self.assertEqual([r["id"] for r in runtime.api.status()["lights"]], ["pendant", "area"])
        self.pair(runtime)
        self.assertEqual((adapter.truth().state, adapter.truth().connection["blocked"]), ("unsupported", "unsupported"))
        self.assertTrue(adapter.truth().paired)
        self.assertTrue(adapter.truth().connection["direct_paired"])
        caps = adapter.capabilities().public()
        self.assertFalse(any(caps[k] for k in ("on_off", "colour", "effects", "spatial")))
        for path, body in (("/api/start", {}), ("/api/stop", dict(look="default")),
                           ("/api/stop", dict(look="off")), ("/api/effects/play", dict(effect="wled:0"))):
            with self.subTest(path=path, body=body):
                status, value = self.post(runtime, path, **body)
                self.assertEqual((status, value), (400, dict(error="unsupported")))
        for method, args in (("apply_colours", (None,)), ("play_effect", (None,)), ("set_power", (True,)),
                             ("set_power", (False,)), ("publish_frame", (None,))):
            self.assertEqual(getattr(adapter, method)(*args, context=self.context()).error, "unsupported")
        self.assertEqual(self.model.commands, [])
        self.assertEqual(adapter.bridge._leases, {})
        self.assertEqual(self.post(runtime, "/api/pairing/start"), (200, dict(contract_version=3, paired=True)))

    def test_pending_reuses_original_window_and_poll_floor_and_expires_at_30(self):
        runtime = self.runtime()
        bridge = runtime.registry.get("area").adapter.bridge
        self.post(runtime, "/api/pairing/start")
        job = bridge._job
        self.assertFalse(bridge.poll_pairing())
        self.clock.advance(1)
        self.assertFalse(bridge.poll_pairing())
        self.assertEqual(len([c for c in self.model.calls if c.kind == "pair"]), 1)
        self.clock.advance(10)
        self.assertEqual(self.post(runtime, "/api/pairing/start")[0], 202)
        self.assertIs(bridge._job, job)
        self.assertEqual(job.deadline, 30)
        self.clock.advance(19)
        self.model.button = True
        self.assertFalse(bridge.poll_pairing())
        self.assertIsNone(bridge._job)
        self.assertFalse(bridge.direct_paired)
        self.assertFalse(bridge._store.destination.exists())

    def test_failed_save_never_claims_pairing(self):
        runtime = self.runtime()
        adapter = runtime.registry.get("area").adapter
        self.post(runtime, "/api/pairing/start")
        self.model.button = True
        with patch.object(v3, "_atomic", side_effect=OSError("synthetic-private-exception")):
            with self.assertLogs(v3.LOGGER, level="WARNING") as logs:
                self.assertFalse(adapter.bridge.poll_pairing())
        self.assertFalse(adapter.pairing_status())
        self.assertFalse(adapter.bridge._store.destination.exists())
        self.assertNotIn("synthetic-private-exception", str(logs.output))

    def test_pairing_key_survives_restart_and_first_binding_changes_fingerprint_once(self):
        runtime = self.runtime()
        adapter = self.pair(runtime)
        authority = adapter.bridge._store.destination
        manifest_path = self.files.state / "lights/area/binding.json"
        old = json.loads(manifest_path.read_bytes())
        self.assertEqual(old["journals"], [])
        self.assertEqual(authority.stat().st_mode & 0o777, 0o600)
        self.assertEqual(authority.parent.stat().st_mode & 0o777, 0o700)
        runtime.close()
        runtime = self.runtime()
        adapter = runtime.registry.get("area").adapter
        self.assertIsNone(adapter.refresh("health", context=self.context()).error)
        self.assertTrue(adapter.pairing_status())
        self.assertEqual(json.loads(manifest_path.read_bytes()), old)
        runtime.close()
        self.row["options"]["binding"] = json.loads(json.dumps(asdict(self.model.binding)))
        runtime = self.runtime()
        bound = runtime.registry.get("area").adapter
        self.assertIs(type(bound), hue.HueAdapter)
        self.assertEqual(bound.bridge._store.destination, authority)
        self.assertEqual(bound.bridge._transport._key(), self.model._synthetic_app)
        self.assertNotEqual(json.loads(manifest_path.read_bytes())["binding"], old["binding"])
        self.assertIsNone(bound.refresh("health", context=self.context()).error)
        self.assertIsNone(bound.refresh("layout", context=self.context()).error)
        self.assertEqual(bound.truth().state, "ready")
        self.assertIsNone(bound.set_power(False, context=self.context()).error)
        fingerprint = manifest_path.read_bytes()
        runtime.close()
        runtime = self.runtime()
        self.assertIs(type(runtime.registry.get("area").adapter), hue.HueAdapter)
        self.assertEqual(manifest_path.read_bytes(), fingerprint)

    def test_only_exact_empty_bridge_fingerprint_can_transition(self):
        for mutation in ("endpoint", "output", "journals", "bound"):
            with self.subTest(mutation=mutation):
                files = Files()
                self.addCleanup(files.close)
                files.value = deepcopy(self.files.value)
                runtime = v3.Runtime(files.config(), producer=farbspiel, clock=self.clock)
                self.addCleanup(runtime.close)
                runtime.close()
                path = files.state / "lights/area/binding.json"
                manifest = json.loads(path.read_bytes())
                row = files.value["lights"][1]
                row["options"]["binding"] = json.loads(json.dumps(asdict(self.model.binding)))
                if mutation == "endpoint":
                    row["endpoint"]["port"] += 1
                elif mutation == "output":
                    row["physical_outputs"] = ["different-output"]
                elif mutation == "journals":
                    manifest["journals"] = ["direct/recovery"]
                else:
                    manifest["binding"] = "0" * 64
                path.write_text(json.dumps(manifest))
                before = path.read_bytes()
                runtime = v3.Runtime(files.config(), producer=farbspiel, clock=self.clock)
                self.addCleanup(runtime.close)
                self.assertIs(type(runtime.registry.get("area").adapter), v3.InertAdapter)
                self.assertEqual(path.read_bytes(), before)
                runtime.close()

    def test_editing_an_element_name_after_first_seal_preserves_binding_and_authority(self):
        runtime = self.runtime()
        authority = self.pair(runtime).bridge._store.destination
        before_authority = authority.read_bytes()
        runtime.close()
        self.row["options"]["binding"] = json.loads(json.dumps(asdict(self.model.binding)))
        runtime = self.runtime()
        manifest = self.files.state / "lights/area/binding.json"
        sealed = manifest.read_bytes()
        runtime.close()
        self.row["options"]["binding"]["elements"][0]["name"] = "Reviewed new name"
        runtime = v3.Runtime(self.files.config(), producer=farbspiel, clock=self.clock)
        self.addCleanup(runtime.close)
        adapter = runtime.registry.get("area").adapter
        self.assertIs(type(adapter), hue.HueAdapter)
        self.assertFalse(adapter.observe().ambiguous)
        self.assertEqual(adapter.binding.elements[0].name, "Reviewed new name")
        self.assertEqual(manifest.read_bytes(), sealed)
        self.assertEqual(authority.read_bytes(), before_authority)
        self.assertEqual(self.model.commands, [])

    def test_invalid_supplied_binding_still_refuses_before_state_io(self):
        for binding in (None, {}, dict(area="incomplete")):
            with self.subTest(binding=binding):
                self.row["options"]["binding"] = binding
                self.files.write()
                with self.assertRaises(v3.ConfigurationError):
                    v3.load_config(self.files.environ)
                self.assertEqual(list(self.files.state.iterdir()), [])
        self.assertEqual(self.requests, [])

    def test_other_bound_area_keeps_working_with_shared_pairing(self):
        binding = self.model.add_disjoint_area()
        other = deepcopy(self.row)
        other.update(id="area-two", physical_outputs=["other-output"])
        other["options"]["binding"] = json.loads(json.dumps(asdict(binding)))
        self.files.value["lights"].append(other)
        runtime = self.runtime()
        only = self.pair(runtime)
        bound = runtime.registry.get("area-two").adapter
        self.assertIs(only.bridge, bound.bridge)
        self.assertIsNone(bound.refresh("health", context=self.context()).error)
        self.assertEqual(bound.truth().state, "ready")
        self.assertIsNone(bound.set_power(False, context=self.context()).error)
        self.assertEqual(len(self.model.commands), len(binding.elements))
        self.assertEqual(only.truth().state, "unsupported")

    def test_pairing_status_logs_and_repr_never_expose_authority(self):
        stream, out, err = io.StringIO(), io.StringIO(), io.StringIO()
        handler = logging.StreamHandler(stream)
        logging.getLogger().addHandler(handler)
        self.addCleanup(logging.getLogger().removeHandler, handler)
        with redirect_stdout(out), redirect_stderr(err):
            runtime = self.runtime()
            adapter = self.pair(runtime)
            adapter.refresh("health", context=self.context())
            values = repr((runtime.api.status(), adapter, adapter.snapshot(), adapter.bridge,
                           adapter.bridge._transport, adapter.bridge._store, runtime.config))
            runtime.close()
        diagnostic = stream.getvalue() + out.getvalue() + err.getvalue() + values
        for value in (self.model._synthetic_app, self.model._synthetic_client, "application_key", "client_key"):
            self.assertNotIn(value, diagnostic)


class BridgeOnlySchedulerTests(HueFixture, unittest.TestCase):
    def drive(self, runtime, *, seconds=361):
        # Exercise the real surface choice, dispatch, deadlines and diagnostics;
        # only transport and time are fake. No scheduler methods are replaced.
        with patch.object(v3.LOGGER, "warning") as warning:
            for _ in range(seconds):
                runtime.scheduler.work("area")
                self.clock.advance(1)
        surfaces = {surface for lid, surface in runtime.scheduler.last_attempt if lid == "area"}
        return surfaces, [call.args[0] for call in warning.call_args_list]

    def test_surface_selection_never_reads_authority(self):
        runtime = self.runtime()
        adapter = runtime.registry.get("area").adapter
        for paired in (False, True):
            if paired:
                self.pair(runtime)
            with patch.object(adapter.bridge._store, "load", side_effect=AssertionError("custody read")) as load, \
                    patch.object(v3.os, "lstat", side_effect=AssertionError("metadata read")) as metadata:
                if paired:
                    runtime.scheduler._validate_hue_authority(adapter, self.clock.now)
                self.assertEqual(runtime.scheduler._surface("area", adapter, self.clock.now),
                                 "health" if paired else "pairing")
            load.assert_not_called()
            metadata.assert_not_called()

    def test_unchanged_invalid_authority_is_validated_once(self):
        runtime = self.runtime()
        custody = runtime.registry.get("area").adapter.bridge._store
        custody.destination.write_bytes(b"{}")
        custody.destination.chmod(0o600)
        with patch.object(custody, "load", wraps=custody.load) as load:
            surfaces, logs = self.drive(runtime)
        self.assertEqual(load.call_count, 1)
        self.assertEqual(surfaces, {"pairing"})
        self.assertEqual(logs, [])
        self.assertEqual(self.requests, [])

    def test_authority_changes_are_revalidated_at_most_once_per_health_period(self):
        runtime = self.runtime()
        adapter = runtime.registry.get("area").adapter
        custody = adapter.bridge._store
        custody.destination.write_bytes(b"{}")
        custody.destination.chmod(0o600)
        with patch.object(custody, "load", wraps=custody.load) as load:
            self.drive(runtime, seconds=1)
            # Atomic replacement changes inode even with identical size/mtime.
            replacement = custody.destination.with_name("replacement")
            replacement.write_bytes(b"[]")
            replacement.chmod(0o600)
            os.utime(replacement, ns=(custody.destination.stat().st_atime_ns,
                                      custody.destination.stat().st_mtime_ns))
            os.replace(replacement, custody.destination)
            self.drive(runtime, seconds=9)
            self.assertEqual(load.call_count, 1)
            self.drive(runtime, seconds=1)
            self.assertEqual(load.call_count, 2)
            custody.destination.write_bytes(json.dumps(dict(application_key=self.model._synthetic_app,
                                                            client_key=self.model._synthetic_client)).encode())
            custody.destination.chmod(0o644)
            self.drive(runtime, seconds=10)
            self.assertEqual(load.call_count, 3)
            self.assertEqual(self.requests, [])
            custody.destination.chmod(0o600)
            self.model.authorized = True
            self.drive(runtime, seconds=10)
        self.assertTrue(adapter.pairing_status())
        self.assertEqual(runtime.scheduler.errors, 0)
        self.assertEqual({surface for lid, surface in runtime.scheduler.last_attempt}, {"pairing", "health"})

    def test_threaded_shared_bridge_never_revokes_authority_or_logs_scheduler_errors(self):
        # Regression from the gate's race_rt.py: actual start()/executor threads,
        # one bridge-only row and one bound area sharing the real custody lock.
        binding = self.model.add_disjoint_area()
        other = deepcopy(self.row)
        other.update(id="area-two", physical_outputs=["other-output"])
        other["options"]["binding"] = json.loads(json.dumps(asdict(binding)))
        self.files.value["lights"].append(other)
        runtime = self.runtime()
        bridge = self.pair(runtime).bridge
        bound = runtime.registry.get("area-two").adapter
        self.assertIs(bound.bridge, bridge)
        self.assertIsNone(bound.refresh("health", context=self.context()).error)
        stop, revoked, outside_lane = threading.Event(), threading.Event(), threading.Event()
        read, revoke = v3.PrivateFile.read, bridge._revoke_authority

        def delayed_read(private, **kwargs):
            if private.path == bridge._store.destination:
                if not bridge._io_lock.locked():
                    # Deterministically expose a passive read racing a bound
                    # request on r3, without replacing scheduler or lane logic.
                    outside_lane.set()
                    revoked.wait(.5)
                time.sleep(.005)
            return read(private, **kwargs)

        def record_revoke():
            revoked.set()
            return revoke()

        def ticker():
            while not stop.wait(.01):
                self.clock.advance(.02)

        ticker_thread = threading.Thread(target=ticker, daemon=True)
        with patch.object(v3.PrivateFile, "read", delayed_read), \
                patch.object(bridge, "_revoke_authority", side_effect=record_revoke) as revokes, \
                patch.object(v3.LOGGER, "warning") as warning:
            ticker_thread.start()
            runtime.scheduler.start()
            try:
                stop.wait(2)
            finally:
                runtime.scheduler.close()
                stop.set()
                ticker_thread.join()
        self.assertEqual(revokes.call_count, 0)
        self.assertEqual(runtime.scheduler.errors, 0)
        self.assertFalse(any("v3-scheduler-error" in c.args[0] for c in warning.call_args_list))
        self.assertFalse(outside_lane.is_set())
        self.assertTrue(bridge.direct_paired)
        self.assertEqual(bound.truth().state, "ready")
        self.assertIn(("area-two", "hue-guard"), runtime.scheduler.last_attempt)
        self.assertIn(("area-two", "current"), runtime.scheduler.last_attempt)
        self.assertGreater(len(self.requests), 5)
        self.assertEqual(self.model.commands, [])
        self.assertEqual(self.model.frames, [])

    def test_ha_routed_hue_without_binding_keeps_full_surface_set(self):
        # Same inventory shape as the gate's haroute.py, without HA socket I/O.
        self.row["options"]["binding"] = json.loads(json.dumps(asdict(self.model.binding)))
        row = deepcopy(self.row)
        row["options"].pop("binding")
        token = self.files.root / "ha-authority"
        token.write_bytes(b"synthetic-private-material")
        token.chmod(0o600)
        direct = dict(route="direct", endpoint=row.pop("endpoint"))
        ha = dict(route="ha", endpoint=dict(address="127.0.0.1", port=18123), credential_file=str(token),
                  ha=dict(entities=["light.reference"], reviewed=True, profile="hue", user="reference_user"))
        row.update(id="area-ha", route="ha", routes=[direct, ha], physical_outputs=["ha-output"])
        self.files.value["lights"].append(row)
        runtime = self.runtime()
        adapter = runtime.registry.get("area-ha").adapter
        self.assertEqual(type(adapter).__name__, "HomeAssistantAdapter")
        self.assertIn("area-ha", runtime.hue_lights)
        self.assertNotIn("area-ha", runtime.scheduler.hue_bridge_only)
        surfaces = set()
        for _ in range(10):
            surface = runtime.scheduler._surface("area-ha", adapter, self.clock.now)
            if surface is None:
                break
            surfaces.add(surface)
            runtime.scheduler.due[("area-ha", surface)] = self.clock.now + 300
        self.assertEqual(surfaces, {"health", "current", "layout", "effect-list", "events", "hue-guard", "pairing"})

    def test_unpaired_bridge_only_is_silent_for_several_minutes(self):
        runtime = self.runtime()
        adapter = runtime.registry.get("area").adapter
        job = runtime.hue_jobs[adapter.config.credential_owner]
        with patch.object(adapter.bridge, "poll_pairing", wraps=adapter.bridge.poll_pairing) as pairing, \
                patch.object(adapter, "refresh", wraps=adapter.refresh) as refresh, \
                patch.object(job, "guard", wraps=job.guard) as guard:
            surfaces, logs = self.drive(runtime)
        self.assertEqual(surfaces, {"pairing"})
        self.assertEqual(pairing.call_count, 181)
        refresh.assert_not_called()
        guard.assert_not_called()
        self.assertEqual(logs, [])
        self.assertEqual(runtime.scheduler.errors, 0)
        self.assertEqual(self.requests, [])
        self.assertEqual(self.model.commands, [])
        self.assertEqual(self.model.frames, [])

    def test_invalid_stored_authority_stays_silent_and_pairing_only(self):
        runtime = self.runtime()
        authority = runtime.registry.get("area").adapter.bridge._store.destination
        for material, mode in ((b"{}", 0o600),
                               (json.dumps(dict(application_key=self.model._synthetic_app,
                                                client_key=self.model._synthetic_client)).encode(), 0o644)):
            with self.subTest(mode=mode):
                authority.write_bytes(material)
                authority.chmod(mode)
                surfaces, logs = self.drive(runtime)
                self.assertEqual(surfaces, {"pairing"})
                self.assertEqual(logs, [])
                self.assertEqual(runtime.scheduler.errors, 0)
                self.assertEqual(self.requests, [])

    def test_scheduler_pairing_transitions_to_health_only_and_survives_restart(self):
        runtime = self.runtime()
        adapter = runtime.registry.get("area").adapter
        self.assertEqual(self.post(runtime, "/api/pairing/start")[0], 202)
        self.model.button = True
        surfaces, logs = self.drive(runtime, seconds=1)
        self.assertEqual(surfaces, {"pairing"})
        self.assertEqual(logs, [])
        self.assertTrue(adapter.pairing_status())
        self.assertTrue(adapter.bridge._store.destination.exists())
        for restarted in (False, True):
            with self.subTest(restarted=restarted):
                if restarted:
                    runtime.close()
                    runtime = self.runtime()
                    adapter = runtime.registry.get("area").adapter
                    self.assertFalse(adapter.pairing_status())  # no network validation at construction
                runtime.scheduler.last_attempt.clear()
                self.requests.clear()
                surfaces, logs = self.drive(runtime)
                self.assertEqual(surfaces, {"health"})
                self.assertEqual(logs, [])
                self.assertEqual(runtime.scheduler.errors, 0)
                self.assertTrue(adapter.pairing_status())
                self.assertTrue(self.requests)
                self.assertEqual(set(self.requests), {("GET", "/clip/v2/resource/entertainment_configuration")})
                self.assertEqual(self.model.commands, [])
                self.assertEqual(self.model.frames, [])
                self.assertEqual(adapter.bridge._leases, {})

    def test_expected_bridge_health_failures_are_refused_with_the_correct_word(self):
        runtime = self.runtime()
        self.pair(runtime)
        for failure, word in (("offline", "device-unreachable"), ("unauthorized", "not-paired")):
            with self.subTest(failure=failure):
                self.model.offline = self.model.unauthorized = False
                setattr(self.model, failure, True)
                runtime.scheduler.log_after.clear()
                surfaces, logs = self.drive(runtime)
                self.assertEqual(surfaces, {"health"})
                self.assertGreater(len(logs), 1)
                self.assertEqual(set(logs), {
                    f"v3-scheduler-refused light=area surface=health error={word}"})
                self.assertEqual(runtime.scheduler.errors, 0)

    def test_bound_area_keeps_its_exact_surface_set_before_and_after_pairing(self):
        self.row["options"]["binding"] = json.loads(json.dumps(asdict(self.model.binding)))
        runtime = self.runtime()
        adapter = runtime.registry.get("area").adapter
        self.assertIs(type(adapter), hue.HueAdapter)
        expected = {"health", "current", "layout", "effect-list", "hue-guard", "pairing"}
        for paired in (False, True):
            with self.subTest(paired=paired):
                if paired:
                    self.pair(runtime)
                    runtime.scheduler.last_attempt.clear()
                surfaces, _ = self.drive(runtime)
                self.assertEqual(surfaces, expected)
        self.assertEqual(self.model.commands, [])
        self.assertEqual(self.model.frames, [])


class ReadoutTests(HueFixture, unittest.TestCase):
    def prepared(self):
        from service import hue_binding_readout as readout
        runtime = self.runtime()
        adapter = self.pair(runtime)
        runtime.close()
        self.model.resources["entertainment_configuration"] = [self.model.area()]
        args = argparse.Namespace(config=str(self.files.path), state_directory=str(self.files.state),
                                  light="area", output=str(self.files.root / "binding-candidates.json"))
        return readout, args, adapter.bridge._store.destination

    def run_readout(self, readout, args):
        return readout.execute(args, environ={}, clock=self.clock, wait=self.clock.advance)

    def test_readout_file_is_private_and_each_binding_accepted_unchanged(self):
        readout, args, _ = self.prepared()
        second = self.model.add_disjoint_area()
        self.model.resources["entertainment_configuration"] = [self.model.area(), self.model.area(1001)]
        before = len(self.requests)
        result, code = self.run_readout(readout, args)
        self.assertEqual((result, code), (dict(areas=2, counts=[dict(elements=3, channels=6)] * 2,
                                               skipped=0, reasons={}), 0))
        path = Path(args.output)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(path.stat().st_nlink, 1)
        values = json.loads(path.read_bytes())["bindings"]
        for value in values:
            original = deepcopy(value)
            v3._hue_binding(value)
            self.assertEqual(value, original)
            self.row["options"]["binding"] = value
            self.files.config()
        self.assertEqual(set(v["area"] for v in values), {self.model.binding.area, second.area})
        self.assertEqual(len(self.requests[before:]), 4)
        self.assertTrue(all(method == "GET" for method, _ in self.requests[before:]))
        self.assertEqual(self.model.commands, [])
        self.assertNotIn(self.model._synthetic_app.encode(), path.read_bytes())
        self.assertNotIn(self.model._synthetic_client.encode(), path.read_bytes())

    def test_only_unrepresentable_area_refuses_without_an_empty_file(self):
        readout, args, _ = self.prepared()
        # The existing reviewed validator requires at least two channels in
        # strip_order; a single-channel area cannot be represented unchanged.
        self.model.area()["channels"] = self.model.area()["channels"][:1]
        self.assertEqual(self.run_readout(readout, args), (dict(error="unsupported-area", skipped=1,
            reasons={"unrepresentable-area": 1}), 2))
        self.assertFalse(Path(args.output).exists())

    def test_readout_rejects_unresolved_members(self):
        readout, args, _ = self.prepared()
        self.model.resources["device"] = []
        self.assertEqual(self.run_readout(readout, args), (dict(error="unsupported-area", skipped=1,
            reasons={"unresolved-members": 1}), 2))
        self.assertFalse(Path(args.output).exists())

    def test_unusual_areas_are_skipped_while_valid_candidates_remain_unchanged(self):
        readout, args, _ = self.prepared()
        # Mix a one-channel area and an unresolved service with an area whose
        # channels are malformed. Sort the malformed area before the good row.
        self.model.resources["entertainment_configuration"] = [
            self.model.area(), deepcopy(self.model.area())]
        malformed = self.model.resources["entertainment_configuration"][1]
        malformed.update(id="00000000-0000-0000-0000-000000000000", channels=[])
        one = deepcopy(self.model.area())
        one.update(id="00000000-0000-0000-0000-000000000002", channels=one["channels"][:1])
        unresolved = deepcopy(self.model.area())
        unresolved.update(id="00000000-0000-0000-0000-000000000003")
        unresolved["channels"][0]["members"][0]["service"]["rid"] = "00000000-0000-0000-0000-000000000999"
        self.model.resources["entertainment_configuration"] += [one, unresolved]
        self.assertEqual(self.run_readout(readout, args), (dict(areas=1,
            counts=[dict(elements=3, channels=6)], skipped=3,
            reasons={"unrepresentable-area": 2, "unresolved-members": 1}), 0))
        values = json.loads(Path(args.output).read_bytes())["bindings"]
        self.assertEqual(len(values), 1)
        self.assertEqual(values[0]["area"], self.model.binding.area)
        original = deepcopy(values[0])
        v3._hue_binding(values[0])
        self.assertEqual(values[0], original)
        self.row["options"]["binding"] = values[0]
        self.model.resources["entertainment_configuration"] = [self.model.area()]
        runtime = self.runtime()
        bound = runtime.registry.get("area").adapter
        self.assertIs(type(bound), hue.HueAdapter)
        self.assertIsNone(bound.refresh("health", context=self.context()).error)
        # Placeholder physical roles still require review before commissioning.
        self.assertEqual(self.model.commands, [])

    def test_empty_area_inventory_refuses_without_creating_output(self):
        readout, args, _ = self.prepared()
        self.model.resources["entertainment_configuration"] = []
        self.assertEqual(self.run_readout(readout, args),
                         (dict(error="unsupported-area", skipped=0, reasons={}), 2))
        self.assertFalse(Path(args.output).exists())

    def test_config_state_authority_and_output_custody_refused_without_network(self):
        readout, args, authority = self.prepared()
        before = len(self.requests)
        for path, modes in ((self.files.path, (0o644, 0o600)), (self.files.state, (0o755, 0o700)),
                            (authority, (0o644, 0o600)), (authority.parent, (0o755, 0o700)),
                            (self.files.root, (0o755, 0o700))):
            with self.subTest(path=path.name):
                path.chmod(modes[0])
                self.assertEqual(self.run_readout(readout, args)[1], 2)
                path.chmod(modes[1])
                self.assertFalse(Path(args.output).exists())
        self.assertEqual(len(self.requests), before)

    def test_symlinks_hardlinks_and_existing_output_are_refused(self):
        readout, args, authority = self.prepared()
        target = Path(args.output)
        target.symlink_to(authority)
        self.assertEqual(self.run_readout(readout, args)[1], 2)
        target.unlink()  # this test's own temporary symlink only
        target.write_text("existing")
        target.chmod(0o600)
        self.assertEqual(self.run_readout(readout, args), (dict(error="output-exists"), 2))
        self.assertEqual(target.read_text(), "existing")
        args.output = str(self.files.root / "new-output.json")
        linked = self.files.root / "authority-link"
        os.link(authority, linked)
        self.assertEqual(self.run_readout(readout, args)[1], 2)
        self.assertFalse(Path(args.output).exists())

    def test_output_symlink_refusal_has_exact_output_labels(self):
        readout, args, _ = self.prepared()
        existing = self.files.root / "retained-output.json"
        existing.write_bytes(b"private-existing-output")
        target = Path(args.output)
        target.symlink_to(existing)
        before = len(self.requests)
        result, code = self.run_readout(readout, args)
        self.assertEqual((result, code), (dict(error="operation-failed stage=output "
                                                "light=- field=output check=symlink"), 2))
        self.assertNotIn(str(self.files.root), json.dumps(result))
        self.assertTrue(target.is_symlink())
        self.assertEqual(existing.read_bytes(), b"private-existing-output")
        self.assertEqual(len(self.requests), before)

    def test_authority_symlink_and_symlinked_output_parent_are_refused(self):
        readout, args, authority = self.prepared()
        parent_link = self.files.root / "linked-output-directory"
        parent_link.symlink_to(self.recovery, target_is_directory=True)
        args.output = str(parent_link / "candidates.json")
        before = len(self.requests)
        self.assertEqual(self.run_readout(readout, args)[1], 2)
        args.output = str(self.files.root / "candidates.json")
        saved = authority.with_name("retained-authority")
        authority.rename(saved)
        authority.symlink_to(saved)
        self.assertEqual(self.run_readout(readout, args), (dict(error="not-paired"), 2))
        self.assertEqual(len(self.requests), before)
        self.assertFalse(Path(args.output).exists())

    def test_missing_stored_authority_never_uses_deployment_credential(self):
        readout, args, authority = self.prepared()
        source = self.files.root / "deployment-authority"
        authority.rename(source)
        self.row["credential_file"] = str(source)
        self.files.write()
        before = len(self.requests)
        self.assertEqual(self.run_readout(readout, args), (dict(error="not-paired"), 2))
        self.assertEqual(len(self.requests), before)
        self.assertFalse(Path(args.output).exists())

    def test_output_creation_race_cannot_follow_or_replace_symlink(self):
        readout, args, authority = self.prepared()
        original = readout.write_private
        before = authority.read_bytes()
        def race(target, value):
            target.symlink_to(authority)
            original(target, value)
        with patch.object(readout, "write_private", race):
            self.assertEqual(self.run_readout(readout, args)[1], 2)
        self.assertTrue(Path(args.output).is_symlink())
        self.assertEqual(authority.read_bytes(), before)

    def test_wrapper_imports_from_an_arbitrary_working_directory(self):
        script = Path(__file__).resolve().parents[1] / "scripts/hue-binding-readout.py"
        result = subprocess.run([sys.executable, str(script), "--help"], cwd=self.files.root,
                                capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0)
        self.assertIn(b"--state-directory", result.stdout)
        self.assertEqual(result.stderr, b"")

    def test_running_runtime_is_refused_and_missing_authority_never_pairs(self):
        from service import hue_binding_readout as readout
        runtime = self.runtime()
        args = argparse.Namespace(config=str(self.files.path), state_directory=str(self.files.state),
                                  light="area", output=str(self.files.root / "candidates.json"))
        before = len(self.requests)
        self.assertEqual(self.run_readout(readout, args), (dict(error="v3-runtime-must-be-off"), 2))
        runtime.close()
        self.assertEqual(self.run_readout(readout, args), (dict(error="not-paired"), 2))
        self.assertEqual(len(self.requests), before)
        self.assertFalse(Path(args.output).exists())

    def test_cli_prints_counts_only_and_never_private_errors_or_values(self):
        readout, args, _ = self.prepared()
        original_execute = readout.execute
        def execute(value):
            return original_execute(value, environ={}, clock=self.clock, wait=self.clock.advance)
        stream, err = io.StringIO(), io.StringIO()
        argv = ["--config", args.config, "--light", args.light, "--state-directory", args.state_directory,
                "--output", args.output]
        with patch.object(readout, "execute", execute), redirect_stdout(stream), redirect_stderr(err):
            self.assertEqual(readout.main(argv), 0)
        self.assertEqual(json.loads(stream.getvalue()), dict(areas=1, counts=[dict(elements=3, channels=6)],
                                                            skipped=0, reasons={}))
        self.assertEqual(err.getvalue(), "")
        diagnostic = stream.getvalue() + err.getvalue() + repr(args)
        for value in (self.model._synthetic_app, self.model._synthetic_client, self.model.binding.area,
                      self.model.binding.elements[0].service, "Element 1", "application_key", "client_key"):
            self.assertNotIn(value, diagnostic)
        args.output = str(self.files.root / "failure.json")
        with patch.object(hue.HueHTTPS, "request", side_effect=RuntimeError(self.model._synthetic_app)):
            result, code = self.run_readout(readout, args)
        self.assertEqual(code, 2)
        self.assertNotIn(self.model._synthetic_app, repr(result))

    def test_cli_contains_adapter_warnings_on_success_and_failure_and_restores_logger(self):
        readout, args, _ = self.prepared()
        logger = logging.getLogger(hue.__name__)
        self.addCleanup(setattr, logger, "disabled", logger.disabled)
        original_execute = readout.execute
        for disabled, fail in ((False, False), (False, True), (True, False), (True, True)):
            with self.subTest(disabled=disabled, fail=fail):
                logger.disabled = disabled
                args.output = str(self.files.root / f"quiet-{disabled}-{fail}.json")
                def warn(method, path):
                    hue._log_warnings([dict(description="synthetic-private-warning")])
                    logger.warning("synthetic-private-log-value")
                    if fail:
                        raise RuntimeError("synthetic-private-exception")
                self.model.before_request = warn
                def execute(value):
                    return original_execute(value, environ={}, clock=self.clock, wait=self.clock.advance)
                out, err = io.StringIO(), io.StringIO()
                handler = logging.StreamHandler(err)
                argv = ["--config", args.config, "--light", args.light, "--state-directory", args.state_directory,
                        "--output", args.output]
                with patch.object(logger, "handlers", [handler]), patch.object(readout, "execute", execute), \
                        redirect_stdout(out), redirect_stderr(err):
                    self.assertEqual(readout.main(argv), 2 if fail else 0)
                self.assertEqual(err.getvalue(), "")
                self.assertEqual(logger.disabled, disabled)
                result = json.loads(out.getvalue())
                self.assertEqual(result, dict(error="device-unreachable") if fail else
                    dict(areas=1, counts=[dict(elements=3, channels=6)], skipped=0, reasons={}))
                self.assertNotIn("synthetic-private", out.getvalue())


class PrivateOutputTests(unittest.TestCase):
    def setUp(self):
        from service import hue_binding_readout as readout
        self.readout = readout
        self.files = Files()
        self.addCleanup(self.files.close)
        self.target = self.files.root / "candidates.json"
        self.value = dict(bindings=[dict(name="synthetic-private-candidate")])
        self.raw = readout.canonical_bytes(self.value)

    def test_final_name_appears_only_after_private_complete_file_is_synced(self):
        readout = self.readout
        real_open, real_fsync, real_rename = os.open, os.fsync, readout._rename_new
        synced, opened = [], []
        def checked_open(name, flags, mode=0o777, *, dir_fd=None):
            if dir_fd is not None:
                self.assertTrue(flags & os.O_EXCL)
                self.assertTrue(flags & os.O_NOFOLLOW)
                self.assertEqual(mode, 0o600)
                opened.append(name)
            return real_open(name, flags, mode, dir_fd=dir_fd)
        def sync(fd):
            if not stat.S_ISDIR(os.fstat(fd).st_mode):
                self.assertFalse(self.target.exists())
                scratch = list(self.files.root.glob(".pending-*"))
                self.assertEqual(len(scratch), 1)
                self.assertEqual(scratch[0].read_bytes(), self.raw)
                self.assertEqual(scratch[0].stat().st_mode & 0o777, 0o600)
                synced.append("file")
            else:
                self.assertEqual(self.target.read_bytes(), self.raw)
                synced.append("directory")
            return real_fsync(fd)
        def rename(directory, source, target):
            self.assertEqual(synced, ["file"])
            self.assertEqual(opened, [source])
            self.assertFalse(self.target.exists())
            return real_rename(directory, source, target)
        with patch.object(os, "open", checked_open), patch.object(os, "fsync", sync), \
                patch.object(readout, "_rename_new", rename):
            readout.write_private(self.target, self.value)
        self.assertEqual(synced, ["file", "directory"])
        self.assertEqual(self.target.read_bytes(), self.raw)
        self.assertEqual(self.target.stat().st_nlink, 1)
        self.assertEqual(list(self.files.root.glob(".pending-*")), [])

    def test_every_write_stage_failure_cleans_scratch_and_never_leaves_truncated_output(self):
        readout = self.readout
        real_fdopen, real_fchmod, real_fsync, real_rename = os.fdopen, os.fchmod, os.fsync, readout._rename_new
        for stage in ("fdopen", "chmod", "write", "flush", "file-sync", "rename", "directory-sync"):
            with self.subTest(stage=stage):
                target = self.files.root / f"{stage}.json"
                def fdopen(*args, **kwargs):
                    if stage == "fdopen":
                        raise OSError("synthetic-private-failure")
                    stream = real_fdopen(*args, **kwargs)
                    class FaultyStream:
                        def __enter__(self):
                            stream.__enter__()
                            return self
                        def __exit__(self, *exc):
                            return stream.__exit__(*exc)
                        def fileno(self):
                            return stream.fileno()
                        def write(self, raw):
                            if stage == "write":
                                stream.write(raw[:len(raw) // 2])
                                raise OSError("synthetic-private-failure")
                            return stream.write(raw)
                        def flush(self):
                            if stage == "flush":
                                raise OSError("synthetic-private-failure")
                            return stream.flush()
                    return FaultyStream()
                def chmod(fd, mode):
                    if stage == "chmod":
                        raise OSError("synthetic-private-failure")
                    return real_fchmod(fd, mode)
                def sync(fd):
                    is_directory = stat.S_ISDIR(os.fstat(fd).st_mode)
                    if stage == ("directory-sync" if is_directory else "file-sync"):
                        raise OSError("synthetic-private-failure")
                    return real_fsync(fd)
                def rename(*args):
                    if stage == "rename":
                        raise OSError("synthetic-private-failure")
                    return real_rename(*args)
                with patch.object(os, "fdopen", fdopen), patch.object(os, "fchmod", chmod), \
                        patch.object(os, "fsync", sync), patch.object(readout, "_rename_new", rename):
                    with self.assertRaises(OSError):
                        readout.write_private(target, self.value)
                self.assertEqual(list(self.files.root.glob(".pending-*")), [])
                if stage == "directory-sync":
                    self.assertEqual(target.read_bytes(), self.raw)
                else:
                    self.assertFalse(target.exists())

    def test_destination_created_at_publication_is_never_replaced(self):
        readout = self.readout
        real_rename = readout._rename_new
        for kind in ("regular", "symlink", "hardlink"):
            with self.subTest(kind=kind):
                target = self.files.root / f"racing-{kind}.json"
                retained = self.files.root / f"retained-{kind}"
                retained.write_bytes(b"retained-private-evidence")
                def race(directory, source, name):
                    if kind == "regular":
                        target.write_bytes(b"existing-output")
                    elif kind == "symlink":
                        target.symlink_to(retained)
                    else:
                        os.link(retained, target)
                    return real_rename(directory, source, name)
                with patch.object(readout, "_rename_new", race):
                    with self.assertRaises(readout.Refused) as refused:
                        readout.write_private(target, self.value)
                self.assertEqual(refused.exception.args, ("output-exists",))
                self.assertEqual(target.read_bytes(), b"existing-output" if kind == "regular" else
                                 b"retained-private-evidence")
                self.assertEqual(retained.read_bytes(), b"retained-private-evidence")
                self.assertEqual(target.is_symlink(), kind == "symlink")
                self.assertEqual(list(self.files.root.glob(".pending-*")), [])

    def test_scratch_collision_does_not_remove_an_entry_this_write_did_not_create(self):
        readout = self.readout
        retained = self.files.root / ".pending-collision"
        retained.write_bytes(b"retained-private-evidence")
        with patch.object(readout.uuid, "uuid4", return_value=SimpleNamespace(hex="collision")):
            with self.assertRaises(readout.Refused):
                readout.write_private(self.target, self.value)
        self.assertEqual(retained.read_bytes(), b"retained-private-evidence")
        self.assertFalse(self.target.exists())

    def test_missing_exclusive_rename_support_fails_closed_and_cleans_scratch(self):
        readout = self.readout
        with patch.object(readout.ctypes, "CDLL", return_value=SimpleNamespace()):
            with self.assertRaises(OSError) as error:
                readout.write_private(self.target, self.value)
        self.assertEqual(error.exception.errno, readout.errno.ENOTSUP)
        self.assertFalse(self.target.exists())
        self.assertEqual(list(self.files.root.glob(".pending-*")), [])


if __name__ == "__main__":
    unittest.main()
