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
import subprocess
import sys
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
        self.assertEqual((result, code), (dict(areas=2, counts=[dict(elements=3, channels=6)] * 2), 0))
        path = Path(args.output)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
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

    def test_unrepresentable_area_refuses_whole_readout(self):
        readout, args, _ = self.prepared()
        # The existing reviewed validator requires at least two channels in
        # strip_order; a single-channel area cannot be represented unchanged.
        self.model.area()["channels"] = self.model.area()["channels"][:1]
        self.assertEqual(self.run_readout(readout, args), (dict(error="unsupported-area"), 2))
        self.assertFalse(Path(args.output).exists())

    def test_readout_rejects_unresolved_members(self):
        readout, args, _ = self.prepared()
        self.model.resources["device"] = []
        self.assertEqual(self.run_readout(readout, args), (dict(error="unsupported-area"), 2))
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
        self.assertEqual(json.loads(stream.getvalue()), dict(areas=1, counts=[dict(elements=3, channels=6)]))
        diagnostic = stream.getvalue() + err.getvalue() + repr(args)
        for value in (self.model._synthetic_app, self.model._synthetic_client, self.model.binding.area,
                      self.model.binding.elements[0].service, "Element 1", "application_key", "client_key"):
            self.assertNotIn(value, diagnostic)
        args.output = str(self.files.root / "failure.json")
        with patch.object(hue.HueHTTPS, "request", side_effect=RuntimeError(self.model._synthetic_app)):
            result, code = self.run_readout(readout, args)
        self.assertEqual(code, 2)
        self.assertNotIn(self.model._synthetic_app, repr(result))


if __name__ == "__main__":
    unittest.main()
