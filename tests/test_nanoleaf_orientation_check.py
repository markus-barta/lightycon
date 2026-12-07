"""Operator orientation check using only the strict in-process Nanoleaf fake."""

import argparse
from contextlib import contextmanager, redirect_stdout, redirect_stderr
from copy import deepcopy
import fcntl
import io
import json
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

from service import nanoleaf_orientation_check as check
from service import v3_runtime as v3
from service.adapters import nanoleaf as nl
from service.adapters.base import ColourFrame, PlaySettings, Sample, DispatchContext
from fakes.nanoleaf_fake import NanoleafFake
from test_v3_runtime import Clock, Files, light


class OrientationCheckTests(unittest.TestCase):
    def setUp(self):
        # A test accidentally constructing the production transport fails before
        # any socket is opened. Every successful run injects the strict fake.
        guard = patch.object(nl, "SocketHTTPTransport", side_effect=AssertionError("fake only"))
        guard.start()
        self.addCleanup(guard.stop)
        network = patch("socket.socket", side_effect=AssertionError("no device sockets"))
        network.start()
        self.addCleanup(network.stop)

    @contextmanager
    def fixture(self, angle=0):
        files, clock = Files(), Clock()
        fake = NanoleafFake(clock, zero=False)
        fake.layout["layout"].update(numPanels=9, positionData=[
            dict(panelId=11 + y * 3 + x, x=x * 100, y=-y * 100, o=0,
                 shapeType=3 if x == y == 0 else 2)
            for y in range(3) for x in range(3)])
        fake.layout["globalOrientation"]["value"] = angle
        fake.current = "Reference"
        fake.state["colorMode"] = "effect"
        fake.state["brightness"]["value"] = 37
        row = light("probe", "nanoleaf", index=3)
        row["options"] = dict(panels=list(range(11, 20)), verified_canvas=True)
        source = files.root / "authority"
        source.write_bytes(fake.load())
        source.chmod(0o600)
        row["credential_file"] = str(source)
        files.value["lights"] = [files.value["lights"][0], row]
        args = argparse.Namespace(config=str(files.path), light="probe", hold=20,
                                  state_directory=str(files.state))
        try:
            yield files, row, clock, fake, args
        finally:
            files.close()

    def run_check(self, f, **kwargs):
        files, row, clock, fake, args = f
        files.write()
        def transport(address, port):
            self.assertEqual(address, "127.0.0.1")
            self.assertEqual(port, 10003)
            return fake
        return check.execute(args, environ={}, clock=clock, wait=kwargs.pop("wait", clock.advance),
                             transport_factory=transport, **kwargs)

    def test_exact_hand_computed_panel_colours_at_four_rotations_and_restore(self):
        # Native rows are 11 12 13 / 14 15 16 / 17 18 19, with y negated.
        # Screen clockwise 90 maps (x,y) to (200-y,x); no production geometry
        # helper computes these expected membership sets or RGB values.
        expected = {
            0: ({11, 12, 13}, {14, 17}, {15, 16, 18, 19}),
            90: ({11, 14, 17}, {18, 19}, {12, 13, 15, 16}),
            180: ({17, 18, 19}, {13, 16}, {11, 12, 14, 15}),
            270: ({13, 16, 19}, {11, 12}, {14, 15, 17, 18}),
        }
        for angle, groups in expected.items():
            with self.subTest(angle=angle), self.fixture(angle) as f:
                before = deepcopy(f[3].state), f[3].current
                output, code = self.run_check(f)
                self.assertEqual((output["verdict"], code), ("passed", 0), output)
                self.assertTrue(output["restored"])
                self.assertEqual(output["rotation"], str(angle))
                self.assertEqual(output["panels"], dict(red=3, green=2, white=4))
                bulk = [c for c in f[3].commands if c.points]
                self.assertEqual(len(bulk), 1)
                pixels = {pid: (r, g, b) for pid, r, g, b in bulk[0].fields}
                for ids, rgb in zip(groups, ((255, 0, 0), (0, 255, 0), (24, 24, 24))):
                    self.assertEqual({pid for pid, colour in pixels.items() if colour == rgb}, ids)
                self.assertEqual((f[3].state, f[3].current), before)
                journal = f[0].state / "lights/probe/routes/direct/recovery.json"
                saved = json.loads(journal.read_text())
                self.assertEqual(saved["work"], [])
                self.assertIsNone(saved["epoch"])
                self.assertEqual(f[3].auth_requests, 0)
                encoded = json.dumps(output)
                for private in ("Reference", "Second", "panel:", "127.0.0.1", "synthetic-fixture-only", str(f[0].root)):
                    self.assertNotIn(private, encoded)

    def test_other_rotation_class_and_confirmed_config(self):
        for confirmed in (False, True):
            with self.subTest(confirmed=confirmed), self.fixture(45) as f:
                f[1]["options"]["orientation_confirmed"] = confirmed
                output, code = self.run_check(f)
                self.assertEqual(code, 0, output)
                self.assertEqual(output["rotation"], "other")

    def test_dynamic_display_and_selector_switches_hold_then_restore(self):
        for initial, final in (("*Dynamic*", "*Dynamic*"), ("*Static*", "*Dynamic*"),
                               ("*Dynamic*", "*Static*")):
            with self.subTest(initial=initial, final=final), self.fixture(90) as f:
                before = deepcopy(f[3].state), f[3].current
                request = f[3].request
                held = []
                def firmware(method, path, **kwargs):
                    reply = request(method, path, **kwargs)
                    if method == "PUT" and path == "/effects" and "write" in kwargs["body"]:
                        f[3].current = initial
                    return reply
                def wait(seconds):
                    if seconds <= .1:
                        if not held:
                            self.assertEqual(f[3].current, initial)
                            f[3].current = final
                        self.assertEqual(f[3].current, final)
                        self.assertTrue(f[3].state["on"]["value"])
                        self.assertEqual(f[3].state["brightness"]["value"], 70)
                        held.append(seconds)
                    f[2].advance(seconds)
                with patch.object(f[3], "request", side_effect=firmware):
                    output, code = self.run_check(f, wait=wait)
                self.assertEqual((output["verdict"], code), ("passed", 0), output)
                self.assertTrue(output["restored"])
                self.assertAlmostEqual(sum(held), f[4].hold)
                self.assertEqual((f[3].state, f[3].current), before)
                restores = [c for c in f[3].commands if c.operation == "effect"]
                self.assertEqual(len(restores), 1)
                self.assertGreaterEqual(restores[0].at, f[4].hold)

    def test_pattern_readback_settle_retries_once_and_still_requires_owned_state(self):
        for persistent in (False, True):
            with self.subTest(persistent=persistent), self.fixture() as f:
                request = f[3].request
                observations = []
                def stale(method, path, **kwargs):
                    reply = request(method, path, **kwargs)
                    if method == "GET" and path == "/effects/select" and f[3].current == "*Static*":
                        observations.append(True)
                        if persistent or len(observations) == 1:
                            return f[3]._reply("Reference")
                    return reply
                with patch.object(f[3], "request", side_effect=stale):
                    output, code = self.run_check(f)
                steps = [s for s in output["steps"] if s["step"] == "readback"]
                self.assertEqual(len(steps), 2)
                self.assertEqual(steps[0]["outcome"], "mismatch")
                self.assertEqual(steps[1]["outcome"], "mismatch" if persistent else "confirmed")
                self.assertEqual(code, 3 if persistent else 0, output)
                self.assertEqual(output["restored"], not persistent)
                self.assertEqual(any(s["step"] == "hold" for s in output["steps"]), not persistent)
                self.assertEqual(len([c for c in f[3].commands if c.points]), 1)

    def test_restores_prior_off_power_brightness_and_effect(self):
        with self.fixture() as f:
            f[3].state["on"]["value"] = False
            f[3].current = "Second"
            before = deepcopy(f[3].state)
            request = f[3].request
            writes = []
            def firmware(method, path, **kwargs):
                reply = request(method, path, **kwargs)
                if method == "PUT":
                    body = kwargs["body"]
                    writes.append((path, deepcopy(body)))
                    # Model firmware that powers on for effect/brightness writes,
                    # even when an off field appears in the same request.
                    if path == "/effects" or "brightness" in body:
                        f[3].state["on"]["value"] = True
                return reply
            with patch.object(f[3], "request", side_effect=firmware):
                output, code = self.run_check(f)
            self.assertEqual(code, 0, output)
            self.assertTrue(output["restored"])
            self.assertEqual(f[3].state, before)
            self.assertEqual(f[3].current, "Second")
            self.assertEqual(writes[-3:], [
                ("/effects", {"select": "Second"}),
                ("/state", {"brightness": {"value": 37}}),
                ("/state", {"on": {"value": False}}),
            ])

    def test_dynamic_display_still_detects_foreign_power_brightness_or_effect(self):
        changes = (lambda f: f.state["on"].update(value=False),
                   lambda f: f.state["brightness"].update(value=19),
                   lambda f: setattr(f, "current", "Second"),
                   lambda f: setattr(f, "current", "*Solid*"))
        for change in changes:
            with self.subTest(change=change), self.fixture() as f:
                request = f[3].request
                changed = []
                def firmware(method, path, **kwargs):
                    reply = request(method, path, **kwargs)
                    if method == "PUT" and path == "/effects" and "write" in kwargs["body"]:
                        f[3].current = "*Dynamic*"
                    return reply
                def wait(seconds):
                    if seconds <= .1 and not changed:
                        self.assertEqual(f[3].current, "*Dynamic*")
                        change(f[3])
                        changed.append(True)
                    f[2].advance(seconds)
                with patch.object(f[3], "request", side_effect=firmware):
                    output, code = self.run_check(f, wait=wait)
                self.assertEqual((output["verdict"], code), ("changed-by-someone-else", 3), output)
                self.assertFalse(output["restored"])
                self.assertEqual(len(f[3].commands), 2)
                self.assertFalse(any(s["step"] == "restore" for s in output["steps"]))

    def test_foreign_power_brightness_or_effect_change_never_restores(self):
        changes = (lambda f: f.state["on"].update(value=False),
                   lambda f: f.state["brightness"].update(value=19),
                   lambda f: setattr(f, "current", "Second"))
        for change in changes:
            with self.subTest(change=change), self.fixture() as f:
                changed = []
                def wait(seconds):
                    if seconds <= .1 and not changed:
                        change(f[3])
                        changed.append(deepcopy(f[3].state))
                    f[2].advance(seconds)
                output, code = self.run_check(f, wait=wait)
                self.assertEqual((output["verdict"], code), ("changed-by-someone-else", 3), output)
                self.assertFalse(output["restored"])
                self.assertEqual(len(f[3].commands), 2)
                self.assertFalse(any(s["step"] == "restore" for s in output["steps"]))

    def test_change_during_restore_health_is_detected(self):
        with self.fixture() as f:
            def wait(seconds):
                f[2].advance(seconds)
                if seconds <= .1:
                    def changed(method, resource):
                        f[3].current = "Second"
                    f[3].before = changed
            output, code = self.run_check(f, wait=wait)
            self.assertEqual(code, 3, output)
            self.assertEqual(len(f[3].commands), 2)

    def test_signals_during_hold_and_restore_cannot_cancel_cleanup(self):
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=number), self.fixture(90) as f:
                stop = threading.Event()
                signalled = []
                def wait(seconds):
                    f[2].advance(seconds)
                    if seconds <= .1 and not signalled:
                        signalled.append(True)
                        os.kill(os.getpid(), number)
                        def again(method, resource):
                            os.kill(os.getpid(), signal.SIGTERM)
                            f[3].before = again
                        f[3].before = again
                with check.termination(stop):
                    output, code = self.run_check(f, wait=wait, stop=stop)
                self.assertEqual((output["verdict"], code), ("interrupted-restored", 128 + number), output)
                self.assertTrue(output["restored"])
                self.assertEqual(f[3].current, "Reference")
                self.assertEqual(f[3].state["brightness"]["value"], 37)

    def test_signal_before_write_refuses_without_mutation(self):
        with self.fixture() as f:
            stop = threading.Event()
            stop.signal = signal.SIGTERM
            output, code = self.run_check(f, stop=stop)
            self.assertEqual((output["verdict"], code), ("refused", 2))
            self.assertEqual(f[3].commands, [])

    def test_static_solid_unknown_effect_and_zero_brightness_refuse(self):
        for effect in ("*Static*", "*Solid*", "*Dynamic*", "Unknown"):
            with self.subTest(effect=effect), self.fixture() as f:
                f[3].current = effect
                output, code = self.run_check(f)
                self.assertEqual(code, 2, output)
                self.assertEqual(f[3].commands, [])
        with self.fixture() as f:
            f[3].state["brightness"]["value"] = 0
            output, code = self.run_check(f)
            self.assertEqual(code, 2, output)
            self.assertEqual(f[3].commands, [])

    def test_unpaired_missing_invalid_and_unauthorized_authority_refuse(self):
        for mode in ("missing", "invalid", "unauthorized"):
            with self.subTest(mode=mode), self.fixture() as f:
                if mode == "missing":
                    f[1].pop("credential_file")
                elif mode == "invalid":
                    Path(f[1]["credential_file"]).write_bytes(b"not a credential")
                else:
                    f[3]._authorized = False
                output, code = self.run_check(f)
                self.assertEqual(code, 2, output)
                self.assertEqual(f[3].commands, [])
                self.assertEqual(f[3].auth_requests, 0)

    def test_stored_authority_takes_precedence_over_configured_source(self):
        with self.fixture() as f:
            f[0].write()
            runtime = argparse.Namespace(config=f[0].config(), clock=f[2], resources=[], foreign=lambda *a, **k: None)
            factory = v3.AdapterFactory(runtime)
            row = runtime.config.lights[1]
            directory = factory.directory(row)[0] / "credentials"
            directory.mkdir(mode=0o700)
            authority = directory / "authority"
            authority.write_bytes(f[3].load())
            authority.chmod(0o600)
            # A different syntactically valid source must never replace stored
            # direct authority. No pairing or authority rewrite is permitted.
            Path(f[1]["credential_file"]).write_bytes(b"different-synthetic-authority")
            output, code = self.run_check(f)
            self.assertEqual(code, 0, output)
            self.assertEqual(authority.read_bytes(), f[3].load())

    def test_non_direct_non_nanoleaf_listed_and_missing_light_refuse_before_io(self):
        for mode in ("ha", "kind", "listed", "missing"):
            with self.subTest(mode=mode), self.fixture() as f:
                if mode == "ha":
                    f[1]["route"] = "ha"
                    f[1]["ha"] = dict(entities=["light.reference"], reviewed=True, profile="nanoleaf", user="reference")
                elif mode == "kind":
                    f[1]["kind"] = "wled"
                    f[1].pop("options")
                elif mode == "listed":
                    f[1]["listed_only"] = True
                else:
                    f[4].light = "absent-private-input"
                output, code = self.run_check(f)
                self.assertEqual(code, 2, output)
                self.assertEqual(f[3].requests, [])
                self.assertEqual(list(f[0].state.iterdir()), [])
                self.assertNotIn("absent-private-input", json.dumps(output))

    def test_unverified_membership_unsupported_shape_invalid_and_degenerate_layout_refuse(self):
        for mode in ("unverified", "membership", "shape", "invalid", "degenerate"):
            with self.subTest(mode=mode), self.fixture() as f:
                rows = f[3].layout["layout"]["positionData"]
                if mode == "unverified":
                    f[1]["options"]["verified_canvas"] = False
                elif mode == "membership":
                    f[1]["options"]["panels"].pop()
                elif mode == "shape":
                    rows[0]["shapeType"] = 0
                elif mode == "invalid":
                    rows[0]["x"] = "invalid"
                else:
                    for row in rows:
                        row["x"] = 0
                output, code = self.run_check(f)
                self.assertEqual(code, 2, output)
                self.assertEqual(f[3].commands, [])

    def test_invalid_hold_and_configuration_refuse_without_io(self):
        for seconds in (0, -1, 60.01, float("nan"), float("inf")):
            with self.subTest(hold=seconds), self.fixture() as f:
                f[4].hold = seconds
                output, code = self.run_check(f)
                self.assertEqual(code, 2)
                self.assertEqual(f[3].requests, [])
        with self.fixture() as f:
            f[1]["options"]["unknown"] = "private-config-data"
            output, code = self.run_check(f)
            self.assertEqual(code, 2)
            self.assertNotIn("private-config-data", json.dumps(output))

    def test_sixty_second_hold_renews_health_and_restores(self):
        with self.fixture() as f:
            f[4].hold = 60
            output, code = self.run_check(f)
            self.assertEqual(code, 0, output)
            self.assertTrue(output["restored"])
            self.assertGreaterEqual(f[2]().mono, 60)

    def test_offline_malformed_state_layout_size_and_unrecoverable_transport_refuse(self):
        for mode in ("offline", "state", "size", "transport"):
            with self.subTest(mode=mode), self.fixture() as f:
                if mode == "offline":
                    f[3].fault = "offline"
                elif mode == "state":
                    f[3].state["on"]["value"] = 1
                elif mode == "size":
                    f[3].layout["layout"]["positionData"] *= 30
                else:
                    f[3].recovery_capable = False
                    f[3].reconciliation_barrier = None
                output, code = self.run_check(f)
                self.assertEqual(code, 2, output)
                self.assertEqual(f[3].commands, [])

    def test_rejected_and_known_partial_apply_restore_only_acknowledged_work(self):
        for resource in ("/effects", "/state"):
            with self.subTest(resource=resource), self.fixture() as f:
                request = f[3].request
                rejected = []
                def reject(method, path, **kwargs):
                    if method == "PUT" and path == resource and not rejected:
                        rejected.append(True)
                        return f[3]._reply(status=400)
                    return request(method, path, **kwargs)
                with patch.object(f[3], "request", side_effect=reject):
                    output, code = self.run_check(f)
                self.assertEqual((output["verdict"], code), ("failed", 1), output)
                self.assertTrue(output["restored"])
                self.assertEqual(f[3].current, "Reference")
                self.assertEqual(f[3].state["brightness"]["value"], 37)
                self.assertEqual(len([c for c in f[3].commands if c.points]), 0 if resource == "/effects" else 1)

    def test_uncertain_apply_retains_quarantine_and_never_restores(self):
        with self.fixture() as f:
            f[3].fault = "timeout-after-write"
            output, code = self.run_check(f)
            self.assertEqual((output["verdict"], code), ("failed", 1), output)
            self.assertFalse(output["restored"])
            self.assertEqual(len(f[3].commands), 1)
            saved = json.loads((f[0].state / "lights/probe/routes/direct/recovery.json").read_text())
            self.assertIsNotNone(saved["epoch"])
            self.assertTrue(saved["work"])

    def test_existing_quarantine_or_binding_mismatch_refuses_before_write(self):
        for mode in ("quarantine", "binding"):
            with self.subTest(mode=mode), self.fixture() as f:
                output, code = self.run_check(f)
                self.assertEqual(code, 0, output)
                f[3].commands.clear()
                if mode == "binding":
                    f[1]["options"]["panels"] = [11, 12]
                else:
                    journal = f[0].state / "lights/probe/routes/direct/recovery.json"
                    journal.write_text("{}")
                output, code = self.run_check(f)
                self.assertEqual(code, 2, output)
                self.assertEqual(f[3].commands, [])

    def test_restore_readback_mismatch_retries_then_confirms_or_fails(self):
        for persistent in (False, True):
            with self.subTest(persistent=persistent), self.fixture() as f:
                request = f[3].request
                observations = []
                def stale(method, path, **kwargs):
                    reply = request(method, path, **kwargs)
                    if (method == "GET" and path == "/state" and f[3].current == "Reference"
                            and any(c.points for c in f[3].commands)):
                        observations.append(True)
                        if persistent or len(observations) == 1:
                            state = deepcopy(f[3].state)
                            state["brightness"]["value"] = 70
                            return f[3]._reply(state)
                    return reply
                with patch.object(f[3], "request", side_effect=stale):
                    output, code = self.run_check(f)
                self.assertEqual(code, 1 if persistent else 0, output)
                self.assertEqual(output["restored"], not persistent)
                self.assertEqual(len(observations), 2)
                self.assertEqual(len([c for c in f[3].commands if c.operation == "effect"]), 1)

    def test_restore_readback_transport_retry_and_exhaustion(self):
        for persistent in (False, True):
            with self.subTest(persistent=persistent), self.fixture() as f:
                request = f[3].request
                observations = []
                def failure(method, path, **kwargs):
                    if (method == "GET" and path == "/state" and f[3].current == "Reference"
                            and any(c.points for c in f[3].commands)):
                        observations.append(True)
                        if persistent or len(observations) == 1:
                            raise nl.TransportFailure(may_have_sent=False)
                    return request(method, path, **kwargs)
                with patch.object(f[3], "request", side_effect=failure):
                    output, code = self.run_check(f)
                self.assertEqual(code, 1 if persistent else 0, output)
                self.assertEqual(output["restored"], not persistent)
                steps = [s for s in output["steps"] if s["step"] == "restore-readback"]
                self.assertEqual(steps[0]["retry"], "scheduled")
                self.assertEqual(len(steps), 2)

    def test_restore_write_rejection_is_failed_without_replaying(self):
        with self.fixture() as f:
            request = f[3].request
            attempts = []
            def reject(method, path, **kwargs):
                if method == "PUT" and kwargs["body"] == {"select": "Reference"}:
                    attempts.append(True)
                    return f[3]._reply(status=400)
                return request(method, path, **kwargs)
            with patch.object(f[3], "request", side_effect=reject):
                output, code = self.run_check(f)
            self.assertEqual(code, 1, output)
            self.assertFalse(output["restored"])
            self.assertEqual(attempts, [True])

    def test_cleanup_failure_cannot_report_success(self):
        with self.fixture() as f:
            close = nl.NanoleafAdapter.close
            def failure(adapter):
                close(adapter)
                raise RuntimeError("private-cleanup-detail")
            with patch.object(nl.NanoleafAdapter, "close", failure):
                output, code = self.run_check(f)
            self.assertEqual(code, 1, output)
            self.assertTrue(output["restored"])
            self.assertNotIn("private-cleanup-detail", json.dumps(output))

    def test_runtime_lock_and_unsafe_lock_refuse_before_adapter_io(self):
        for mode in ("locked", "mode", "symlink", "hardlink"):
            with self.subTest(mode=mode), self.fixture() as f:
                lock = f[0].state / "runtime.lock"
                target = f[0].root / "lock-target"
                target.touch(mode=0o600)
                if mode == "symlink":
                    lock.symlink_to(target)
                elif mode == "hardlink":
                    os.link(target, lock)
                else:
                    lock.touch(mode=0o600 if mode == "locked" else 0o644)
                with target.open("r+") if mode in ("symlink", "hardlink") else lock.open("r+") as held:
                    if mode == "locked":
                        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    output, code = self.run_check(f)
                self.assertEqual(code, 2, output)
                self.assertEqual(f[3].requests, [])

    def test_custody_refusals_config_state_credential(self):
        for mode in ("config", "state", "credential", "credential-symlink", "credential-hardlink"):
            with self.subTest(mode=mode), self.fixture() as f:
                f[0].write()
                source = Path(f[1]["credential_file"])
                if mode == "config":
                    # Preserve the unsafe mode when run_check writes the config.
                    original = f[0].write
                    def write():
                        original()
                        f[0].path.chmod(0o644)
                    f[0].write = write
                elif mode == "state":
                    f[0].state.chmod(0o755)
                elif mode == "credential":
                    source.chmod(0o644)
                else:
                    other = f[0].root / "linked-authority"
                    if mode.endswith("symlink"):
                        other.symlink_to(source)
                        f[1]["credential_file"] = str(other)
                    else:
                        os.link(source, other)
                output, code = self.run_check(f)
                self.assertEqual(code, 2, output)
                self.assertEqual(f[3].commands, [])

    def test_adapter_runtime_orientation_refusal_remains_intact(self):
        with self.fixture(90) as f:
            adapter = nl.NanoleafAdapter(
                v3.AdapterConfig("probe", "nanoleaf"), transport=f[3], clock=f[2],
                wait=f[2].advance, load_credential=f[3].load, recovery_store=f[3].recovery_store,
                reviewed_panels=tuple(range(11, 20)), verified_canvas=True)
            for surface in ("health", "layout"):
                adapter.refresh(surface, context=DispatchContext(f[2]().mono + 30, lambda: True))
            self.assertEqual(adapter.read_layout().reason, "orientation-unconfirmed")
            layout, body, counts = check.pattern(adapter)
            frame = ColourFrame(0, PlaySettings(), tuple(Sample(p["id"], dict(hue=0, sat=100))
                                for p in layout.path["points"]), layout.revision)
            result = adapter.apply_colours(frame, context=DispatchContext(f[2]().mono + 30, lambda: True))
            self.assertEqual(result.error, "unsupported")
            self.assertFalse(adapter._orientation_confirmed)
            self.assertEqual(f[3].commands, [])

    def test_cli_invalid_arguments_emit_exactly_one_value_free_json_line(self):
        for argv in ([], ["--config", "private-path", "--light", "probe", "--hold", "secret-argument"],
                     ["--unknown", "secret-argument"]):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = check.main(argv)
            self.assertEqual(code, 2)
            self.assertEqual(len(out.getvalue().splitlines()), 1)
            self.assertEqual(json.loads(out.getvalue())["verdict"], "refused")
            self.assertNotIn("secret-argument", out.getvalue())
            self.assertEqual(err.getvalue(), "")

    def test_cli_default_hold_and_quiet_adapter_logging(self):
        out, err = io.StringIO(), io.StringIO()
        seen = []
        def execute(args, **kwargs):
            seen.append(args.hold)
            self.assertTrue(logging.getLogger(nl.__name__).disabled)
            return check.Check(stop=threading.Event()).output, 0
        with patch.object(check, "execute", side_effect=execute), redirect_stdout(out), redirect_stderr(err):
            code = check.main(["--config", "/private/config.json", "--light", "probe"])
        self.assertEqual(code, 0)
        self.assertEqual(seen, [20])
        self.assertEqual(len(out.getvalue().splitlines()), 1)
        self.assertEqual(err.getvalue(), "")

    def test_script_runs_from_any_directory_and_import_has_no_io(self):
        script = Path(__file__).resolve().parents[1] / "scripts/nanoleaf-orientation-check.py"
        result = subprocess.run([sys.executable, str(script)], cwd="/", capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stderr, "")
        self.assertEqual(json.loads(result.stdout)["verdict"], "refused")


if __name__ == "__main__":
    unittest.main()
