"""Operator check through the runtime factory and real HA socketpair transport.

No device or HA network destination is reachable. Time advances through the
real HA admission budget with a virtual wait; signals use the CLI's handlers.
"""

import argparse
from contextlib import contextmanager, redirect_stdout, redirect_stderr
from copy import deepcopy
import errno
import fcntl
import io
import json
import logging
import os
from pathlib import Path
import re
import signal
import shlex
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from service import ha_route_check as check
from service.adapters import home_assistant as ha
from fakes.ha_fake import FakeHA, FakeHAServer
from test_v3_runtime import Clock, Files, light


class RouteCheckTests(unittest.TestCase):
    @contextmanager
    def fixture(self, kind="nanoleaf", *, route="ha", count=1):
        files = Files()
        clock = Clock()
        core = FakeHA(tuple(f"light.reference_{i}" for i in range(count)))
        core.clock = clock
        try:
            with FakeHAServer(core, socketpairs=True) as server:
                row = light("probe", kind, route=route, index=3)
                row.update(endpoint=dict(address="127.0.0.1", port=8123),
                           credential_file=str(server.token_file.resolve()),
                           ha=dict(entities=list(core._entities), reviewed=True,
                                   profile="hue" if kind == "hue" else "nanoleaf", user="reference_user"))
                files.value["lights"] = [files.value["lights"][0], row]
                if route == "direct":
                    row.pop("ha")
                args = argparse.Namespace(config=str(files.path), light="probe", hold=3,
                                          state_directory=str(files.state), credential_name="ha-authority")
                budget = ha.HABudget(clock=clock, wait=clock.advance)
                factory = lambda **kwargs: check.OnceTransport(**kwargs, socket_factory=server.connect)
                with patch.object(ha, "HABudget", return_value=budget):
                    yield files, row, clock, core, server, args, factory
        finally:
            files.close()

    def run_check(self, fixture, **kwargs):
        files, row, clock, core, server, args, factory = fixture
        files.write()
        return check.execute(args, environ={}, clock=clock, wait=kwargs.pop("wait", clock.advance),
                             transport_factory=factory, **kwargs)

    def test_restore_on_success_uses_runtime_journal_and_reads_credential_once(self):
        with self.fixture() as f:
            files, row, clock, core, server, args, factory = f
            original = deepcopy(core._states)
            opened = []
            real_open = os.open
            def counted(path, *args, **kwargs):
                if os.fspath(path) == str(server.token_file.resolve()):
                    opened.append(True)
                return real_open(path, *args, **kwargs)
            with patch.object(os, "open", counted):
                output, code = self.run_check(f)
            self.assertEqual((output["verdict"], code), ("passed", 0), output)
            self.assertEqual(len(core.calls), 2)
            self.assertEqual(opened, [True])
            self.assertEqual(core.violations, 0)
            for entity, state in original.items():
                self.assertEqual(check.control(core._states[entity]), check.control(state))
            self.assertNotEqual(core.calls[0].fields["brightness_pct"], core.calls[1].fields["brightness_pct"])
            self.assertTrue((files.state / "lights/probe/routes/ha/recovery.json").exists())
            self.assertEqual(output["steps"][-1]["step"], "restore-readback")
            self.assertEqual(output["timings"]["hold_requested_seconds"], 3)

    def test_restores_off_onoff_colour_temperature_rgb_and_effect(self):
        cases = [dict(state="off"), dict(color_mode="onoff", supported_color_modes=["onoff"]),
                 dict(color_mode="color_temp", color_temp_kelvin=4100),
                 dict(color_mode="rgb", rgb_color=[30, 70, 90]), dict(effect="Reference")]
        for attrs in cases:
            with self.subTest(attrs=attrs), self.fixture() as f:
                core = f[3]
                attrs = dict(attrs)
                if "state" in attrs:
                    core.availability(0, attrs.pop("state"))
                core.state(0, **attrs)
                snapshot = check.control(core._states[core._entities[0]])
                output, code = self.run_check(f)
                self.assertEqual((output["verdict"], code), ("passed", 0), output)
                self.assertEqual(check.control(core._states[core._entities[0]]), snapshot)

    def test_foreign_power_brightness_colour_or_effect_prevents_restore(self):
        for change in (lambda c: c.availability(0, "off"), lambda c: c.state(0, brightness=123),
                       lambda c: c.state(0, hs_color=[120, 75]), lambda c: c.state(0, effect="Reference")):
            with self.subTest(change=change), self.fixture() as f:
                def hold(seconds):
                    change(f[3])
                    f[2].advance(seconds)
                output, code = self.run_check(f, wait=hold)
                self.assertEqual((output["verdict"], code), ("changed-by-someone-else", 3), output)
                self.assertEqual(len(f[3].calls), 1)
                self.assertFalse(any(s["step"] == "restore" for s in output["steps"]))

    def test_fresh_comparison_after_restore_health_catches_later_change(self):
        with self.fixture() as f:
            after_hold = []
            def hold(seconds):
                after_hold.append(True)
                f[2].advance(seconds)
            def change(method, path, body):
                if after_hold and path == "/api/":
                    f[3].state(0, brightness=123)
            f[3].before = change
            output, code = self.run_check(f, wait=hold)
            self.assertEqual((output["verdict"], code), ("changed-by-someone-else", 3), output)
            self.assertEqual(len(f[3].calls), 1)

    def test_missing_unreviewed_unknown_or_empty_binding_refused_without_io(self):
        for mutation in ("absent", "unreviewed", "unknown", "empty"):
            with self.subTest(mutation=mutation), self.fixture() as f:
                row = f[1]
                if mutation == "absent":
                    row["route"] = "direct"
                    row.pop("ha")
                elif mutation == "unreviewed":
                    row["ha"]["reviewed"] = False
                elif mutation == "unknown":
                    row["ha"]["profile"] = "unknown"
                else:
                    row["ha"]["entities"] = []
                output, code = self.run_check(f)
                self.assertEqual((output["verdict"], code), ("refused", 2))
                if mutation != "empty":
                    self.assertEqual(output["steps"][-1]["message"], check.BINDING_REFUSAL)
                self.assertEqual(f[3].calls, [])
                self.assertEqual(f[3].reads, [])
                self.assertEqual(list(f[0].state.iterdir()), [])

    def test_available_ha_route_can_be_checked_while_direct_selected(self):
        with self.fixture() as f:
            row = f[1]
            ha_route = {key: row.pop(key) for key in ("endpoint", "credential_file", "ha")}
            row.update(route="direct", routes=[dict(route="direct", endpoint=dict(address="127.0.0.1", port=16021)),
                                               dict(route="ha", **ha_route)])
            output, code = self.run_check(f)
            self.assertEqual((output["verdict"], code, output["route"]), ("passed", 0, "ha"), output)
            self.assertEqual(len(f[3].calls), 2)

    def test_first_panels_transition_refused_without_manifest_write(self):
        with self.fixture() as f:
            files, row, clock, core, server, args, transport = f
            runtime = SimpleNamespace(config=files.config(), clock=clock)
            check.v3.AdapterFactory(runtime).directory(runtime.config.lights[1])
            directory = files.state / "lights/probe"
            before = {str(p.relative_to(directory)): p.read_bytes()
                      for p in directory.rglob("*") if p.is_file()}
            row["options"] = dict(panels=[11, 12])
            with patch.object(check.v3, "AdapterFactory", wraps=check.v3.AdapterFactory) as factory:
                output, code = self.run_check(f)
            factory.assert_called_once()
            self.assertEqual(factory.call_args.kwargs, dict(accept_first_panels=False))
            self.assertEqual((output["verdict"], code), ("refused", 2), output)
            after = {str(p.relative_to(directory)): p.read_bytes()
                     for p in directory.rglob("*") if p.is_file()}
            self.assertEqual(after, before)
            self.assertEqual(core.calls, [])
            self.assertEqual(core.reads, [])

    def test_hue_requires_verified_non_streaming_guard(self):
        for streaming in (None, True, False):
            with self.subTest(streaming=streaming), self.fixture("hue") as f:
                original_adapter = ha.HomeAssistantAdapter
                def guarded(*args, **kwargs):
                    if streaming is not None:
                        core = f[3]
                        core._guard = "binary_sensor.reference_guard"
                        core._states[core._guard] = dict(state="on" if streaming else "off", attributes={})
                        kwargs["hue_guard"] = argparse.Namespace(read_guard=core.read_guard,
                            read_light_state=core.observe_recovery)
                    return original_adapter(*args, **kwargs)
                with patch.object(ha, "HomeAssistantAdapter", side_effect=guarded):
                    output, code = self.run_check(f)
                if streaming is False:
                    self.assertEqual((output["verdict"], code), ("passed", 0), output)
                    self.assertEqual(len(f[3].calls), 2)
                    self.assertTrue(f[3].guard_reads)
                else:
                    self.assertEqual((output["verdict"], code), ("refused", 2), output)
                    self.assertEqual(f[3].calls, [])
                    if streaming is True:
                        self.assertTrue(f[3].guard_reads)
                        # The streaming guard cancels the health generation;
                        # refresh reports that invalidated fence.
                        self.assertEqual(output["steps"][1]["error"], "deadline-exceeded")

    def test_sky_refused_even_with_a_reviewed_binding(self):
        with self.fixture("lametric-sky") as f:
            output, code = self.run_check(f)
            self.assertEqual((output["verdict"], code), ("refused", 2))
            self.assertEqual(output["steps"][-1]["message"], "lametric-sky-has-no-ha-route")
            self.assertEqual(f[3].calls, [])
            self.assertEqual(f[3].reads, [])

    def test_cli_signals_during_hold_restore_and_emit_one_safe_json_line(self):
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=number), self.fixture() as f:
                files, row, clock, core, server, args, factory = f
                files.write()
                original = deepcopy(core._states)
                execute = check.execute
                def hold(seconds):
                    # Adapter diagnostics must not add another output line or
                    # expose private values, even through an installed handler.
                    logging.getLogger(ha.__name__).warning("%s %s %s", server.endpoint,
                        server._authority, core._entities[0])
                    self.assertTrue(callable(signal.getsignal(number)), "signal has no cleanup handler")
                    os.kill(os.getpid(), number)
                    clock.advance(.1)
                def run(cli_args, **kwargs):
                    return execute(cli_args, environ={}, clock=clock, wait=hold, transport_factory=factory, **kwargs)
                stdout, stderr = io.StringIO(), io.StringIO()
                previous = signal.getsignal(number)
                previous_logging = logging.getLogger(ha.__name__).disabled
                with redirect_stdout(stdout), redirect_stderr(stderr), patch.object(check, "execute", side_effect=run):
                    code = check.main(["--config", str(files.path), "--state-directory", str(files.state), "--light", "probe"])
                self.assertEqual(signal.getsignal(number), previous)
                self.assertEqual(logging.getLogger(ha.__name__).disabled, previous_logging)
                self.assertEqual(code, 128 + number)
                lines = stdout.getvalue().splitlines()
                self.assertEqual(len(lines), 1)
                self.assertEqual(json.loads(lines[0])["verdict"], "interrupted-restored")
                combined = stdout.getvalue() + stderr.getvalue()
                for private in ("127.0.0.1", server._authority, *core._entities, "reference_user", str(files.root)):
                    self.assertIsNone(re.search(re.escape(private), combined))
                self.assertEqual(check.control(core._states[core._entities[0]]), check.control(original[core._entities[0]]))

    def test_hold_outside_bounds_is_refused_before_configuration_or_io(self):
        for hold in (-1, 0, 10.01, float("nan"), float("inf")):
            with self.subTest(hold=hold), self.fixture() as f:
                f[5].hold = hold
                with patch.object(check.v3, "load_config", side_effect=AssertionError("unexpected config read")):
                    output, code = self.run_check(f)
                self.assertEqual((output["verdict"], code), ("refused", 2))
                self.assertEqual(output["steps"][-1]["message"], "hold must be greater than 0 and at most 10 seconds")
                json.dumps(output, allow_nan=False)
                self.assertEqual(f[3].calls, [])

    def test_hold_endpoints_are_accepted(self):
        for hold in (.1, 10):
            with self.subTest(hold=hold), self.fixture() as f:
                f[5].hold = hold
                output, code = self.run_check(f)
                self.assertEqual(code, 0, output)

    def test_runtime_lock_refuses_overlap_before_transport_or_journal(self):
        with self.fixture() as f:
            lock = f[0].state / "runtime.lock"
            fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                output, code = self.run_check(f)
            finally:
                os.close(fd)
            self.assertEqual((output["verdict"], code), ("refused", 2))
            self.assertEqual(output["steps"][-1]["message"], "v3-runtime-must-be-off")
            self.assertEqual(f[3].calls, [])
            self.assertEqual(f[3].reads, [])
            self.assertEqual(list(f[0].state.iterdir()), [lock])

    def test_systemd_credential_fallback_and_readonly_mode(self):
        for configured in (False, True):
            with self.subTest(configured=configured), self.fixture() as f:
                files, row, clock, core, server, args, factory = f
                os.chmod(server.token_file, 0o400)
                if not configured:
                    row.pop("credential_file")
                    args.credential_name = server.token_file.name
                files.write()
                output, code = check.execute(args, environ={"CREDENTIALS_DIRECTORY": str(server.token_file.resolve().parent)},
                    clock=clock, wait=clock.advance, transport_factory=factory)
                self.assertEqual((output["verdict"], code), ("passed", 0), output)

    def test_systemd_credential_fallback_refusal_labels(self):
        cases = (("missing-directory", "missing"), ("missing-parent", "missing"),
                 ("directory-access", "access"), ("file-access", "access"),
                 ("mode-0644", "mode"), ("symlink", "symlink"))
        for case, reason in cases:
            with self.subTest(case=case), self.fixture() as f:
                files, row, clock, core, server, args, _ = f
                row.pop("credential_file")
                directory = files.root / "staged-credentials"
                if case == "missing-parent":
                    directory = files.root / "missing-parent" / directory.name
                credential = directory / args.credential_name
                if reason != "missing":
                    directory.mkdir(mode=0o700)
                    if case == "symlink":
                        credential.symlink_to(server.token_file)
                    else:
                        credential.write_bytes(b"synthetic-authority")
                        credential.chmod(0o644 if case == "mode-0644" else 0o400)
                denied = (directory if case == "directory-access" else
                          credential if case == "file-access" else None)
                original_lstat = Path.lstat
                def lstat(path, *args, **kwargs):
                    if path == denied:
                        raise PermissionError(errno.EACCES, "synthetic access refusal", str(path))
                    return original_lstat(path, *args, **kwargs)
                files.write()
                transport = Mock(side_effect=AssertionError("transport forbidden"))
                with patch.object(Path, "lstat", lstat):
                    output, code = check.execute(args, environ={"CREDENTIALS_DIRECTORY": str(directory)},
                        clock=clock, wait=clock.advance, transport_factory=transport)
                self.assertEqual((output["verdict"], code), ("refused", 2))
                self.assertEqual(output["steps"][-1], dict(step="result", outcome="refused",
                    message="invalid v3 configuration stage=credential light=probe "
                            f"field=credential_file check={reason}"))
                self.assertNotIn(str(files.root), json.dumps(output))
                transport.assert_not_called()
                self.assertEqual(core.calls, [])
                self.assertEqual(core.reads, [])

    def test_readonly_credential_directory_preserves_config_and_state_guards(self):
        with self.fixture() as f:
            parent = f[4].token_file.parent
            os.chmod(parent, 0o500)
            try:
                output, code = self.run_check(f)
                self.assertEqual((output["verdict"], code), ("passed", 0), output)
            finally:
                os.chmod(parent, 0o700)
            for path in (f[0].root, f[0].state):
                os.chmod(path, 0o500)
                try:
                    with self.assertRaises(check.v3.ConfigurationError):
                        check.v3.load_config(f[0].environ)
                finally:
                    os.chmod(path, 0o700)

    def test_unsafe_credential_modes_symlinks_and_links_refused(self):
        for mode in (0o644, 0o440, 0o640, 0o660):
            with self.subTest(mode=mode), self.fixture() as f:
                os.chmod(f[4].token_file, mode)
                output, code = self.run_check(f)
                self.assertEqual((output["verdict"], code), ("refused", 2))
                self.assertEqual(f[3].calls, [])
        for link_type in ("symlink", "hardlink"):
            with self.subTest(link=link_type), self.fixture() as f:
                link = f[4].token_file.parent / "linked"
                if link_type == "symlink":
                    link.symlink_to(f[4].token_file)
                else:
                    os.link(f[4].token_file, link)
                f[1]["credential_file"] = str(link.resolve()) if link_type == "hardlink" else str(link.absolute())
                output, code = self.run_check(f)
                self.assertEqual((output["verdict"], code), ("refused", 2))
                self.assertEqual(f[3].calls, [])

    def test_unrestorable_snapshot_refuses_before_mutation(self):
        for attrs in (dict(color_mode="xy", xy_color=[.3, .3]), dict(brightness=None),
                      dict(brightness=0), dict(assumed_state=True), dict(hs_color=None), dict(effect="Unknown")):
            with self.subTest(attrs=attrs), self.fixture() as f:
                f[3].state(0, **attrs)
                output, code = self.run_check(f)
                self.assertEqual((output["verdict"], code), ("refused", 2), output)
                self.assertEqual(f[3].calls, [])

    def test_unconfirmed_look_never_claims_success_or_overwrites_foreign_state(self):
        with self.fixture() as f:
            f[3].echoes = False
            output, code = self.run_check(f)
            self.assertEqual((output["verdict"], code), ("failed-restored", 1), output)
            self.assertEqual(len(f[3].calls), 1)

    def test_real_ha_off_nulls_toggle_onoff_and_restore(self):
        with self.fixture() as f:
            core = f[3]
            core.realistic_off = True
            core.state(0, color_mode="onoff", supported_color_modes=["onoff"], brightness=None, hs_color=None)
            snapshot = check.control(core._states[core._entities[0]])
            seen_off = []
            def hold(seconds):
                attrs = core._states[core._entities[0]]["attributes"]
                self.assertEqual([attrs[k] for k in ("color_mode", "brightness", "effect")], [None] * 3)
                seen_off.append(True)
                f[2].advance(seconds)
            output, code = self.run_check(f, wait=hold)
            self.assertEqual((output["verdict"], code), ("passed", 0), output)
            self.assertTrue(seen_off)
            self.assertEqual([c.service for c in core.calls], ["turn_off", "turn_on"])
            self.assertEqual(check.control(core._states[core._entities[0]]), snapshot)

    def test_real_ha_initially_off_turns_on_then_restores_off(self):
        with self.fixture() as f:
            core = f[3]
            core.realistic_off = True
            core.availability(0, "off")
            output, code = self.run_check(f)
            self.assertEqual((output["verdict"], code), ("passed", 0), output)
            self.assertEqual([c.service for c in core.calls], ["turn_on", "turn_off"])
            self.assertEqual(core.calls[0].fields, {"transition": 0})
            self.assertEqual(core._states[core._entities[0]]["state"], "off")
            self.assertIsNone(core._states[core._entities[0]]["attributes"]["color_mode"])

    def test_brightness_254_cap_uses_actual_baseline_and_restores(self):
        with self.fixture() as f:
            core = f[3]
            core.brightness_cap = 254
            core.state(0, brightness=100)
            seen = []
            def hold(seconds):
                seen.append(core._states[core._entities[0]]["attributes"]["brightness"])
                f[2].advance(seconds)
            output, code = self.run_check(f, wait=hold)
            self.assertEqual((output["verdict"], code), ("passed", 0), output)
            self.assertEqual(set(seen), {254})
            self.assertEqual(core._states[core._entities[0]]["attributes"]["brightness"], 100)
            self.assertEqual(len(core.calls), 2)

    def test_known_partial_apply_restores_only_entity_that_changed(self):
        with self.fixture(count=2) as f:
            core = f[3]
            core.state(1, brightness=51)
            snapshot = deepcopy(core._states)
            original = core.http
            posts = []
            def partial(method, path, body, timeout):
                if method == "POST":
                    posts.append(True)
                    if len(posts) == 2:
                        return ha.HTTPReply(400)
                return original(method, path, body, timeout)
            core.http = partial
            output, code = self.run_check(f)
            self.assertEqual((output["verdict"], code), ("failed-restored", 1), output)
            self.assertEqual([c.points for c in core.calls], [("entity:0",), ("entity:0",)])
            for entity in core._entities:
                self.assertEqual(check.control(core._states[entity]), check.control(snapshot[entity]))

    def test_unconfirmable_brightness_never_restores_a_colour_only_change(self):
        with self.fixture() as f:
            core = f[3]
            def change(method, path, body):
                if method == "POST" and len(core.calls) == 1:
                    core.state(0, brightness=204, hs_color=[30, 70])
            core.after = change
            output, code = self.run_check(f)
            self.assertEqual((output["verdict"], code), ("failed", 1), output)
            self.assertEqual(len(core.calls), 1)
            self.assertEqual(core._states[core._entities[0]]["attributes"]["hs_color"], [30, 70])
            self.assertFalse(any(s["step"] == "restore" for s in output["steps"]))

    def test_person_off_in_first_or_second_readback_never_restores(self):
        for readback in (1, 2):
            with self.subTest(readback=readback), self.fixture() as f:
                core = f[3]
                core.realistic_off = True
                core.echoes = readback == 1
                reads = []
                def change(method, path, body):
                    if method == "GET" and path.startswith("/api/states/") and core.calls:
                        reads.append(True)
                        if len(reads) == readback:
                            core.availability(0, "off")
                core.before = change
                output, code = self.run_check(f)
                self.assertEqual((output["verdict"], code), ("changed-by-someone-else", 3), output)
                self.assertEqual(len(core.calls), 1)
                self.assertEqual(core._states[core._entities[0]]["state"], "off")
                self.assertEqual(len([s for s in output["steps"] if s["step"] == "readback"]), readback)
                self.assertFalse(any(s["step"] == "restore" for s in output["steps"]))

    def test_person_dims_or_brightens_in_first_or_second_readback_never_restores(self):
        for readback in (1, 2):
            for snapshot, brightness in ((204, 150), (204, 230), (60, 30), (60, 120)):
                with self.subTest(readback=readback, snapshot=snapshot, brightness=brightness), self.fixture() as f:
                    core = f[3]
                    core.state(0, brightness=snapshot)
                    core.echoes = readback == 1
                    reads = []
                    def change(method, path, body):
                        if method == "GET" and path.startswith("/api/states/") and core.calls:
                            reads.append(True)
                            if len(reads) == readback:
                                core.state(0, brightness=brightness)
                    core.before = change
                    output, code = self.run_check(f)
                    self.assertEqual((output["verdict"], code), ("failed", 1), output)
                    self.assertEqual(len(core.calls), 1)
                    self.assertEqual(core._states[core._entities[0]]["attributes"]["brightness"], brightness)
                    self.assertEqual(len([s for s in output["steps"] if s["step"] == "readback"]), readback)
                    self.assertFalse(any(s["step"] == "restore" for s in output["steps"]))
                    self.assertIn("lamp may still show the look", output["message"])

    def test_foreign_readback_then_exact_look_never_restores(self):
        for change in ("off", "brightness"):
            for readback in (1, 2):
                with self.subTest(change=change, readback=readback), self.fixture() as f:
                    core = f[3]
                    core.echoes = readback == 1
                    reads = []
                    def changed(method, path, body):
                        if method == "GET" and path.startswith("/api/states/") and core.calls:
                            reads.append(True)
                            if len(reads) == readback:
                                if change == "off":
                                    core.availability(0, "off")
                                else:
                                    core.state(0, brightness=150)
                            elif len(reads) == readback + 1:
                                core.availability(0, "on")
                                core.state(0, brightness=26)
                    core.before = changed
                    output, code = self.run_check(f)
                    self.assertEqual((output["verdict"], code), ("changed-by-someone-else", 3), output)
                    self.assertEqual(len(core.calls), 1)
                    self.assertEqual(core._states[core._entities[0]]["state"], "on")
                    self.assertEqual(core._states[core._entities[0]]["attributes"]["brightness"], 26)
                    self.assertEqual(len([s for s in output["steps"] if s["step"] == "readback"]), readback)
                    self.assertFalse(any(s["step"] == "restore" for s in output["steps"]))

    def test_brightness_ownership_tolerance_is_three(self):
        for snapshot, brightness, owned in ((204, 23, True), (204, 29, True), (204, 22, False),
                                             (204, 30, False), (60, 252, True), (60, 251, False)):
            with self.subTest(snapshot=snapshot, brightness=brightness), self.fixture() as f:
                core = f[3]
                core.state(0, brightness=snapshot)
                def rounded(method, path, body):
                    if method == "POST" and len(core.calls) == 1:
                        core.state(0, brightness=brightness)
                core.after = rounded
                output, code = self.run_check(f)
                self.assertEqual((output["verdict"], code), ("passed", 0) if owned else ("failed", 1), output)
                self.assertEqual(len(core.calls), 2 if owned else 1)
                self.assertEqual(core._states[core._entities[0]]["attributes"]["brightness"],
                                 snapshot if owned else brightness)

    def test_readback_ownership_is_decided_per_entity(self):
        for change in ("off", "colour"):
            with self.subTest(change=change), self.fixture(count=2) as f:
                core = f[3]
                core.realistic_off = True
                def changed(method, path, body):
                    if method == "POST" and len(core.calls) == 2:
                        if change == "off":
                            core.availability(1, "off")
                        else:
                            core.state(1, brightness=204, hs_color=[30, 70])
                core.after = changed
                output, code = self.run_check(f)
                self.assertEqual((output["verdict"], code),
                                 ("changed-by-someone-else", 3) if change == "off" else ("failed", 1), output)
                self.assertEqual([c.points for c in core.calls], [("entity:0",), ("entity:1",), ("entity:0",)])
                self.assertEqual(core._states[core._entities[0]]["attributes"]["brightness"], 204)
                if change == "off":
                    self.assertEqual(core._states[core._entities[1]]["state"], "off")
                else:
                    self.assertEqual(core._states[core._entities[1]]["attributes"]["hs_color"], [30, 70])

    def test_contradictory_readback_keeps_exit_three_when_cleanup_fails(self):
        for failure in ("health", "restore"):
            with self.subTest(failure=failure), self.fixture(count=2) as f:
                core = f[3]
                core.realistic_off = True
                original = core.http
                def changed(method, path, body):
                    if method == "POST" and len(core.calls) == 2:
                        core.availability(1, "off")
                def failing(method, path, body, timeout):
                    if len(core.calls) == 2:
                        if failure == "health" and path == "/api/":
                            return ha.HTTPReply(503)
                        if failure == "restore" and method == "POST":
                            return ha.HTTPReply(400)
                    return original(method, path, body, timeout)
                core.after, core.http = changed, failing
                output, code = self.run_check(f)
                self.assertEqual((output["verdict"], code), ("changed-by-someone-else", 3), output)
                self.assertEqual(core._states[core._entities[1]]["state"], "off")
                self.assertEqual(len(core.calls), 2)
                self.assertEqual(output["steps"][-1]["outcome"], "failed")

    def test_partial_read_keeps_foreign_evidence_when_retry_matches_the_look(self):
        for stage in ("readback", "before-restore"):
            for change in ("off", "brightness", "colour"):
                with self.subTest(stage=stage, change=change), self.fixture(count=2) as f:
                    core = f[3]
                    original_http, original_step = core.http, check.Check.step
                    current, reads, look = [], [], {}
                    def stepped(checker, name, *args, **kwargs):
                        current[:] = [name]
                        return original_step(checker, name, *args, **kwargs)
                    def transient(method, path, body, timeout):
                        if current == [stage] and method == "GET" and path.startswith("/api/states/"):
                            reads.append(path)
                            if len(reads) == 1:
                                look.update(deepcopy(core._states[core._entities[0]]))
                                if change == "off":
                                    core.availability(0, "off")
                                elif change == "brightness":
                                    core.state(0, brightness=123)
                                else:
                                    core.state(0, hs_color=[30, 70])
                            elif len(reads) == 2:
                                core._states[core._entities[0]] = deepcopy(look)
                                return ha.HTTPReply(503)
                        return original_http(method, path, body, timeout)
                    core.http = transient
                    with patch.object(check.Check, "step", stepped):
                        output, code = self.run_check(f)
                    self.assertEqual((output["verdict"], code), ("changed-by-someone-else", 3), output)
                    self.assertEqual([c.points for c in core.calls],
                                     [("entity:0",), ("entity:1",), ("entity:1",)])
                    self.assertEqual(check.control(core._states[core._entities[0]]), check.control(look))
                    self.assertEqual(core._states[core._entities[1]]["attributes"]["brightness"], 204)
                    rows = [s for s in output["steps"] if s["step"] == stage]
                    self.assertEqual(rows[0]["error"], "device-unreachable")
                    self.assertEqual(rows[0]["retry"], "scheduled")
                    self.assertEqual([s["attempt"] for s in rows], [1, 2])

    def test_partial_late_exact_look_is_restored_but_other_controls_are_foreign(self):
        for change in (None, dict(brightness=27), dict(hs_color=[30, 70])):
            with self.subTest(change=change), self.fixture(count=2) as f:
                core = f[3]
                snapshot = {e: check.control(s) for e, s in core._states.items()}
                core.echoes = False
                original_http, original_step = core.http, check.Check.step
                current, reads = [], []
                def stepped(checker, name, *args, **kwargs):
                    current[:] = [name]
                    return original_step(checker, name, *args, **kwargs)
                def late(method, path, body, timeout):
                    if current == ["before-restore"] and method == "GET" and path.startswith("/api/states/"):
                        reads.append(path)
                        if len(reads) == 1:
                            core.state(0, brightness=26)
                            core.state(1, brightness=26)
                            if change:
                                core.state(0, **change)
                            core.echoes = True
                        elif len(reads) == 2:
                            return ha.HTTPReply(503)
                    return original_http(method, path, body, timeout)
                core.http = late
                with patch.object(check.Check, "step", stepped):
                    output, code = self.run_check(f)
                self.assertEqual((output["verdict"], code),
                                 ("failed-restored", 1) if change is None else ("changed-by-someone-else", 3), output)
                restored = [("entity:0",), ("entity:1",)] if change is None else [("entity:1",)]
                self.assertEqual([c.points for c in core.calls], [("entity:0",), ("entity:1",)] + restored)
                for index, entity in enumerate(core._entities):
                    if change is None or index == 1:
                        self.assertEqual(check.control(core._states[entity]), snapshot[entity])
                    else:
                        for key, value in change.items():
                            self.assertEqual(core._states[entity]["attributes"][key], value)
                rows = [s for s in output["steps"] if s["step"] == "before-restore"]
                self.assertEqual(rows[0]["retry"], "scheduled")
                self.assertEqual([s["attempt"] for s in rows], [1, 2])

    def test_partial_late_power_look_is_restored_after_before_restore_retry(self):
        # G1/G3: a power-only look need not match all snapshot attributes.
        for initially_off in (True, False):
            with self.subTest(initially_off=initially_off), self.fixture(count=2) as f:
                core = f[3]
                core.realistic_off = True
                for index in range(2):
                    if initially_off:
                        core.availability(index, "off")
                    else:
                        core.state(index, color_mode="onoff", supported_color_modes=["onoff"],
                                   brightness=None, hs_color=None)
                snapshot = {e: check.control(s) for e, s in core._states.items()}
                core.echoes = False
                original_http, original_step = core.http, check.Check.step
                current, reads = [], []
                def stepped(checker, name, *args, **kwargs):
                    current[:] = [name]
                    return original_step(checker, name, *args, **kwargs)
                def late(method, path, body, timeout):
                    if current == ["before-restore"] and method == "GET" and path.startswith("/api/states/"):
                        reads.append(path)
                        if len(reads) == 1:
                            for index in range(2):
                                core.availability(index, "on" if initially_off else "off")
                            core.echoes = True
                        elif len(reads) == 2:
                            return ha.HTTPReply(503)
                    return original_http(method, path, body, timeout)
                core.http = late
                with patch.object(check.Check, "step", stepped):
                    output, code = self.run_check(f)
                self.assertEqual((output["verdict"], code), ("failed-restored", 1), output)
                self.assertEqual({e: check.control(s) for e, s in core._states.items()}, snapshot)
                self.assertEqual([c.points for c in core.calls],
                                 [("entity:0",), ("entity:1",), ("entity:0",), ("entity:1",)])
                rows = [s for s in output["steps"] if s["step"] == "before-restore"]
                self.assertEqual(rows[0]["retry"], "scheduled")
                self.assertEqual([s["attempt"] for s in rows], [1, 2])
                self.assertEqual(core.violations, 0)

    def test_partial_late_look_is_restored_after_second_readback_exhausts_retry(self):
        # H1/H3: the first complete baseline survives a later partial read.
        for power in (False, True):
            with self.subTest(power=power), self.fixture(count=2) as f:
                core = f[3]
                if power:
                    core.realistic_off = True
                    for index in range(2):
                        core.availability(index, "off")
                snapshot = {e: check.control(s) for e, s in core._states.items()}
                core.echoes = False
                original_http, original_step, original_retry = core.http, check.Check.step, check.Check.retry
                current, readbacks, reads = [], [], []
                def stepped(checker, name, *args, **kwargs):
                    current[:] = [name]
                    return original_step(checker, name, *args, **kwargs)
                def retry(checker, name, action):
                    if name == "readback":
                        readbacks.append(True)
                    return original_retry(checker, name, action)
                def late(method, path, body, timeout):
                    if (len(readbacks) == 2 and current == ["readback"] and method == "GET"
                            and path.startswith("/api/states/")):
                        reads.append(path)
                        if len(reads) == 1:
                            for index in range(2):
                                if power:
                                    core.availability(index, "on")
                                else:
                                    core.state(index, brightness=26)
                            core.echoes = True
                        else:
                            return ha.HTTPReply(503)
                    return original_http(method, path, body, timeout)
                core.http = late
                with patch.object(check.Check, "step", stepped), patch.object(check.Check, "retry", retry):
                    output, code = self.run_check(f)
                self.assertEqual((output["verdict"], code), ("failed-restored", 1), output)
                self.assertEqual({e: check.control(s) for e, s in core._states.items()}, snapshot)
                self.assertEqual([c.points for c in core.calls],
                                 [("entity:0",), ("entity:1",), ("entity:0",), ("entity:1",)])
                rows = [s for s in output["steps"] if s["step"] == "readback"]
                self.assertEqual([s["attempt"] for s in rows], [1, 1, 2])
                self.assertEqual(rows[-1]["retry"], "exhausted")
                self.assertEqual(output["steps"][-1]["message"], "readback-failed")
                self.assertEqual(core.violations, 0)

    def test_partial_foreign_readback_keeps_exit_three_when_cleanup_cannot_read(self):
        for stage in ("restore-health", "before-restore"):
            for change in ("off", "brightness", "colour"):
                with self.subTest(stage=stage, change=change), self.fixture(count=2) as f:
                    core = f[3]
                    original_http, original_step = core.http, check.Check.step
                    current, reads, look = [], [], {}
                    def stepped(checker, name, *args, **kwargs):
                        current[:] = [name]
                        return original_step(checker, name, *args, **kwargs)
                    def transient(method, path, body, timeout):
                        if method == "GET":
                            if current == [stage]:
                                return ha.HTTPReply(503)
                            if current == ["readback"] and path.startswith("/api/states/"):
                                reads.append(path)
                                if len(reads) == 1:
                                    look.update(deepcopy(core._states[core._entities[0]]))
                                    if change == "off":
                                        core.availability(0, "off")
                                    elif change == "brightness":
                                        core.state(0, brightness=123)
                                    else:
                                        core.state(0, hs_color=[30, 70])
                                elif len(reads) == 2:
                                    core._states[core._entities[0]] = deepcopy(look)
                                    return ha.HTTPReply(503)
                        return original_http(method, path, body, timeout)
                    core.http = transient
                    with patch.object(check.Check, "step", stepped):
                        output, code = self.run_check(f)
                    self.assertEqual((output["verdict"], code), ("changed-by-someone-else", 3), output)
                    self.assertEqual([c.points for c in core.calls], [("entity:0",), ("entity:1",)])
                    self.assertFalse(any(s["step"] == "restore" for s in output["steps"]))
                    self.assertEqual(check.control(core._states[core._entities[0]]), check.control(look))
                    self.assertEqual(output["steps"][-1]["message"], stage + "-failed")

    def test_unrestorable_snapshot_is_recorded_before_refusal_without_writes(self):
        for index in (0, 1):
            for reason in ("unavailable", "assumed"):
                with self.subTest(index=index, reason=reason), self.fixture(count=2) as f:
                    core = f[3]
                    original_step = check.Check.step
                    reads_before = []
                    def stepped(checker, name, *args, **kwargs):
                        if name == "snapshot":
                            reads_before.append(len([r for r in core.reads if r[0] == "state"]))
                            if reason == "unavailable":
                                core.availability(index, "unavailable")
                            else:
                                core.state(index, assumed_state=True)
                        return original_step(checker, name, *args, **kwargs)
                    with patch.object(check.Check, "step", stepped):
                        output, code = self.run_check(f)
                    self.assertEqual((output["verdict"], code), ("refused", 2), output)
                    rows = [s for s in output["steps"] if s["step"] == "snapshot"]
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(rows[0]["outcome"], "recorded")
                    self.assertEqual(output["steps"][-1]["message"], "snapshot-not-restorable")
                    self.assertEqual(len([r for r in core.reads if r[0] == "state"]) - reads_before[0], 2)
                    self.assertEqual(core.calls, [])
                    self.assertEqual(core.violations, 0)

    def test_rejected_entity_foreign_readback_keeps_exit_three_when_cleanup_fails(self):
        for stage in ("restore-health", "before-restore"):
            for change in ("off", "brightness"):
                with self.subTest(stage=stage, change=change), self.fixture(count=2) as f:
                    core = f[3]
                    original_http, original_step = core.http, check.Check.step
                    current = []
                    def stepped(checker, name, *args, **kwargs):
                        current[:] = [name]
                        return original_step(checker, name, *args, **kwargs)
                    def failing(method, path, body, timeout):
                        if method == "POST" and body["entity_id"] == [core._entities[1]]:
                            if change == "off":
                                core.availability(1, "off")
                            else:
                                core.state(1, brightness=123)
                            return ha.HTTPReply(400)
                        if current == [stage] and method == "GET":
                            return ha.HTTPReply(503)
                        return original_http(method, path, body, timeout)
                    core.http = failing
                    with patch.object(check.Check, "step", stepped):
                        output, code = self.run_check(f)
                    self.assertEqual((output["verdict"], code), ("changed-by-someone-else", 3), output)
                    self.assertEqual([c.points for c in core.calls], [("entity:0",)])
                    self.assertFalse(any(s["step"] == "restore" for s in output["steps"]))
                    self.assertEqual(core._states[core._entities[1]]["state"], "off" if change == "off" else "on")
                    self.assertEqual(core._states[core._entities[1]]["attributes"]["brightness"],
                                     204 if change == "off" else 123)
                    self.assertEqual(output["steps"][-1]["message"], stage + "-failed")

    def test_partial_apply_never_restores_a_rejected_entity_changed_by_someone_else(self):
        with self.fixture(count=2) as f:
            core = f[3]
            original = core.http
            def partial(method, path, body, timeout):
                if method == "POST" and body["entity_id"] == [core._entities[1]]:
                    core.state(1, brightness=123)
                    return ha.HTTPReply(400)
                return original(method, path, body, timeout)
            core.http = partial
            output, code = self.run_check(f)
            self.assertEqual((output["verdict"], code), ("changed-by-someone-else", 3), output)
            self.assertEqual(core._states[core._entities[0]]["attributes"]["brightness"], 204)
            self.assertEqual(core._states[core._entities[1]]["attributes"]["brightness"], 123)
            self.assertEqual([c.points for c in core.calls], [("entity:0",), ("entity:0",)])

    def test_foreign_change_on_one_entity_does_not_strand_others(self):
        with self.fixture(count=2) as f:
            def hold(seconds):
                f[3].state(1, brightness=123)
                f[2].advance(seconds)
            output, code = self.run_check(f, wait=hold)
            self.assertEqual((output["verdict"], code), ("changed-by-someone-else", 3), output)
            self.assertEqual(f[3]._states[f[3]._entities[0]]["attributes"]["brightness"], 204)
            self.assertEqual(f[3]._states[f[3]._entities[1]]["attributes"]["brightness"], 123)
            self.assertEqual([c.points for c in f[3].calls], [("entity:0",), ("entity:1",), ("entity:0",)])

    def test_signal_handler_only_sets_flag(self):
        stop = check.threading.Event()
        with check.termination(stop):
            handler = signal.getsignal(signal.SIGTERM)
            with patch.object(stop, "set", side_effect=AssertionError("unsafe signal handler")), \
                    patch.object(stop, "is_set", side_effect=AssertionError("unsafe signal handler")):
                handler(signal.SIGTERM, None)
                handler(signal.SIGINT, None)
        self.assertEqual(stop.signal, signal.SIGTERM)

    def test_lagging_look_gets_one_more_read_before_baseline_is_decided(self):
        with self.fixture() as f:
            core = f[3]
            core.echoes = False
            pending = []
            original = core.http
            def lag(method, path, body, timeout):
                if method == "POST":
                    pending.append(body)
                if (method == "GET" and path.startswith("/api/states/") and pending
                        and len([r for r in core.reads if r[0] == "state"]) >= 3):
                    delayed = pending.pop(0)
                    core.state(0, brightness=round(delayed["brightness_pct"] * 255 / 100))
                return original(method, path, body, timeout)
            core.http = lag
            output, code = self.run_check(f)
            self.assertEqual((output["verdict"], code), ("passed", 0), output)
            self.assertEqual(core._states[core._entities[0]]["attributes"]["brightness"], 204)
            self.assertEqual(len([s for s in output["steps"] if s["step"] == "readback"]), 2)

    def test_hold_sleeps_in_at_most_point_one_second_steps(self):
        with self.fixture() as f:
            sleeps = []
            def hold(seconds):
                sleeps.append(seconds)
                f[2].advance(seconds)
            output, code = self.run_check(f, wait=hold)
            self.assertEqual(code, 0, output)
            self.assertTrue(sleeps)
            self.assertLessEqual(max(sleeps), .1)
            self.assertAlmostEqual(sum(sleeps), f[5].hold)

    def test_exact_look_after_both_unconfirmed_reads_is_restored(self):
        with self.fixture() as f:
            core = f[3]
            core.echoes = False
            snapshot = check.control(core._states[core._entities[0]])
            original = core.http
            def late(method, path, body, timeout):
                if (method == "GET" and path.startswith("/api/states/")
                        and len(core.calls) == 1 and len([r for r in core.reads if r[0] == "state"]) >= 4):
                    core.state(0, brightness=26)
                    core.echoes = True
                return original(method, path, body, timeout)
            core.http = late
            output, code = self.run_check(f)
            self.assertEqual((output["verdict"], code), ("failed-restored", 1), output)
            self.assertEqual(len(core.calls), 2)
            self.assertEqual(check.control(core._states[core._entities[0]]), snapshot)
            self.assertEqual(len([s for s in output["steps"] if s["step"] == "readback"]), 2)
            self.assertTrue(any(s["step"] == "restore" for s in output["steps"]))
            self.assertNotIn("message", output)

    def test_other_late_unconfirmed_controls_are_left_untouched(self):
        for attrs in (dict(brightness=27), dict(brightness=150), dict(brightness=26, hs_color=[30, 70]),
                      dict(brightness=26, effect="Reference")):
            with self.subTest(attrs=attrs), self.fixture() as f:
                core = f[3]
                core.echoes = False
                reads = []
                def late(method, path, body):
                    if method == "GET" and path.startswith("/api/states/") and core.calls:
                        reads.append(True)
                        if len(reads) == 3:
                            core.state(0, **attrs)
                core.before = late
                output, code = self.run_check(f)
                self.assertEqual((output["verdict"], code), ("failed", 1), output)
                self.assertEqual(len(core.calls), 1)
                self.assertEqual(next(s for s in output["steps"] if s["step"] == "before-restore")["outcome"],
                                 "unconfirmed-change")
                self.assertIn("lamp may still show the look", output["message"])
                for key, value in attrs.items():
                    self.assertEqual(core._states[core._entities[0]]["attributes"][key], value)

    def test_exact_power_look_after_both_unconfirmed_reads_is_restored(self):
        for initially_off in (True, False):
            with self.subTest(initially_off=initially_off), self.fixture() as f:
                core = f[3]
                core.realistic_off = True
                if initially_off:
                    core.availability(0, "off")
                else:
                    core.state(0, color_mode="onoff", supported_color_modes=["onoff"], brightness=None, hs_color=None)
                snapshot = check.control(core._states[core._entities[0]])
                core.echoes = False
                reads = []
                def late(method, path, body):
                    if method == "GET" and path.startswith("/api/states/") and core.calls:
                        reads.append(True)
                        if len(reads) == 3:
                            core.availability(0, "on" if initially_off else "off")
                            core.echoes = True
                core.before = late
                output, code = self.run_check(f)
                self.assertEqual((output["verdict"], code), ("failed-restored", 1), output)
                self.assertEqual(len(core.calls), 2)
                self.assertEqual(check.control(core._states[core._entities[0]]), snapshot)
                self.assertNotIn("message", output)

    def test_pre_restore_health_and_read_retry_once_and_report_failures(self):
        for stage in ("health", "read"):
            for failures in (1, 2):
                with self.subTest(stage=stage, failures=failures), self.fixture() as f:
                    held, attempts = [], []
                    original = f[3].http
                    def hold(seconds):
                        held.append(True)
                        f[2].advance(seconds)
                    def transient(method, path, body, timeout):
                        selected = path == "/api/" if stage == "health" else path.startswith("/api/states/")
                        if held and method == "GET" and selected and len(attempts) < failures:
                            attempts.append(True)
                            return ha.HTTPReply(503)
                        return original(method, path, body, timeout)
                    f[3].http = transient
                    output, code = self.run_check(f, wait=hold)
                    step = "restore-health" if stage == "health" else "before-restore"
                    rows = [s for s in output["steps"] if s["step"] == step]
                    self.assertEqual(len(rows), 2, output)
                    self.assertEqual(rows[0]["outcome"], "failed" if stage == "read" else "not-sent")
                    self.assertEqual(rows[0]["attempt"], 1)
                    self.assertEqual(rows[1]["attempt"], 2)
                    self.assertEqual(rows[0]["error"], "device-unreachable")
                    self.assertEqual(rows[0]["retry"], "scheduled")
                    if failures == 1:
                        self.assertEqual((output["verdict"], code), ("passed", 0), output)
                        self.assertEqual(len(f[3].calls), 2)
                    else:
                        self.assertEqual((output["verdict"], code), ("failed", 1), output)
                        self.assertEqual(len(f[3].calls), 1)
                        self.assertEqual(rows[1]["error"], "device-unreachable")
                        self.assertEqual(rows[1]["retry"], "exhausted")
                        self.assertEqual(output["steps"][-1]["message"], step + "-failed")

    def test_post_write_readback_retries_503_and_unavailable_once(self):
        for failure in ("503", "unavailable"):
            for failures in (1, 2):
                with self.subTest(failure=failure, failures=failures), self.fixture() as f:
                    core = f[3]
                    original = core.http
                    attempts, backoffs = [], []
                    def transient(method, path, body, timeout):
                        if method == "GET" and path.startswith("/api/states/") and core.calls and len(attempts) < failures:
                            attempts.append(True)
                            if failure == "503":
                                return ha.HTTPReply(503)
                            reply = original(method, path, body, timeout)
                            reply.value["state"] = "unavailable"
                            return reply
                        return original(method, path, body, timeout)
                    def wait(seconds):
                        if seconds == .5:
                            backoffs.append(seconds)
                        f[2].advance(seconds)
                    core.http = transient
                    output, code = self.run_check(f, wait=wait)
                    rows = [s for s in output["steps"] if s["step"] == "readback"]
                    self.assertEqual(len(rows), 2, output)
                    self.assertEqual([s["attempt"] for s in rows], [1, 2])
                    self.assertEqual(rows[0]["retry"], "scheduled")
                    self.assertEqual(backoffs, [.5])
                    if failure == "503":
                        self.assertEqual(rows[0]["error"], "device-unreachable")
                    if failures == 1:
                        self.assertEqual((output["verdict"], code), ("passed", 0), output)
                        self.assertEqual(len(core.calls), 2)
                        self.assertEqual(core._states[core._entities[0]]["attributes"]["brightness"], 204)
                    else:
                        self.assertEqual((output["verdict"], code), ("failed", 1), output)
                        self.assertEqual(len(core.calls), 1)
                        self.assertEqual(rows[1]["retry"], "exhausted")
                        self.assertEqual(output["steps"][-1]["message"], "look-baseline-unavailable")
                        self.assertFalse(any(s["step"] == "restore" for s in output["steps"]))

    def test_readme_production_credential_copy_runs_as_service_user(self):
        readme = (Path(__file__).resolve().parents[1] / "README.md").read_text()
        section = readme.split("### One-shot HA route check", 1)[1].split("## Test", 1)[0]
        commands = re.findall(r"```sh\n(.*?)```", section, re.S)
        commands = [c for c in commands if "systemd-run" in c]
        self.assertEqual(len(commands), 2, "document both fixed and dynamic accounts")
        self.assertEqual(sum("DynamicUser=yes" in c for c in commands), 1)
        for required in ("runtime lock", "only while", "root-owned", "announced quiet slot",
                         "pauses all light control", "pendant included", "-p UID", "-p GID",
                         "nsenter --target", "LoadCredentialEncrypted=ha-authority",
                         "same numeric uid across stops", "id-mapped mounts"):
            self.assertIn(required, section)

        for command in commands:
            dynamic = "DynamicUser=yes" in command
            user = "<service-user>" if dynamic else "lightycon"
            identity = f"{user}:{'yes' if dynamic else 'no'}"
            operator_argv = shlex.split(command)
            self.assertEqual(operator_argv[:2], ["sh", "-c"])
            operator_script = operator_argv[2]
            guard = 'systemctl cat "<v3-unit>" >/dev/null || exit 2'
            self.assertIn(guard, operator_script)
            self.assertLess(operator_script.index(guard), operator_script.index("systemctl is-active"))
            self.assertLess(operator_script.index("systemctl is-active"), operator_script.index("systemd-run"))
            with self.subTest(dynamic=dynamic), self.fixture() as f:
                # Fakes model the service-user boundary; never invoke systemd or switch uid.
                binaries = f[0].root / "bin"
                binaries.mkdir()
                managed = f[0].root / "managed-state"
                managed.mkdir(mode=0o700)
                (managed / "v3").mkdir(mode=0o700)
                state_alias = f[0].root / "state-alias"
                state_alias.symlink_to(managed, target_is_directory=True)
                def stub(name, script):
                    path = binaries / name
                    path.write_text(script)
                    path.chmod(0o700)
                stub("systemctl", '#!/bin/sh\n'
                     'echo "systemctl:$1" >> "$STUB_TRACE"\n'
                     '[ "$2" = "<v3-unit>" ] || exit 99\ncase "$1" in\n'
                     'cat) [ "$TEST_UNIT_EXISTS" = 1 ] || { echo "unknown unit" >&2; exit 1; } ;;\n'
                     'is-active) echo "$TEST_V3_STATE"; [ "$TEST_V3_STATE" = active ] ;;\n'
                     '*) exit 99 ;;\nesac\n')
                stub("systemd-run", f"#!{sys.executable}\n" + '''import json, os, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
properties = dict(args[i + 1].split("=", 1) for i, a in enumerate(args) if a == "-p")
user = properties.get("User", next((a.split("=", 1)[1] for a in args if a.startswith("--uid=")), "root"))
dynamic = properties.get("DynamicUser", "no")
with open(os.environ["STUB_TRACE"], "a") as trace:
    trace.write(f"systemd-run:{user}:{dynamic}\\n")
Path(os.environ["STUB_RUNNER_ARGS"]).write_text(json.dumps(args))
service_env = dict(os.environ, STUB_SERVICE_USER=user, STUB_DYNAMIC_USER=dynamic,
                   CREDENTIALS_DIRECTORY=os.environ["STUB_CREDENTIALS"],
                   STATE_DIRECTORY=os.environ["STUB_STATE"],
                   RUNTIME_DIRECTORY=os.environ["STUB_RUNTIME"])
sys.exit(subprocess.run(args[args.index("/bin/sh"):], env=service_env).returncode)
''')
                real_install = shutil.which("install", path=os.defpath)
                self.assertIsNotNone(real_install)
                stub("install", '#!/bin/sh\nset -eu\n'
                     '[ "$STUB_SERVICE_USER:$STUB_DYNAMIC_USER" = "$STUB_EXPECTED_IDENTITY" ] || exit 98\n'
                     '[ "$#" = 4 ] && [ "$1:$2" = "-m:0600" ] && '
                     '[ "$3" = "$CREDENTIALS_DIRECTORY/ha-authority" ] && '
                     '[ "$4" = "$RUNTIME_DIRECTORY/ha-authority" ] || exit 97\n'
                     'echo "install:$STUB_SERVICE_USER:$STUB_DYNAMIC_USER" >> "$STUB_TRACE"\n'
                     f'exec {shlex.quote(real_install)} "$@"\n')
                stub("python3", f"#!{sys.executable}\n" + '''import json, os, sys
from pathlib import Path
identity = os.environ["STUB_SERVICE_USER"] + ":" + os.environ["STUB_DYNAMIC_USER"]
assert identity == os.environ["STUB_EXPECTED_IDENTITY"]
with open(os.environ["STUB_TRACE"], "a") as trace:
    trace.write("check:" + identity + "\\n")
Path(os.environ["STUB_CHECK_ARGS"]).write_text(json.dumps(sys.argv[1:]))
print("check-started")
''')
                delivered = f[4].token_file.parent / "ha-authority"
                delivered.write_bytes(f[4].token_file.read_bytes())
                delivered.chmod(0o400)
                cases = [(state, True, True) for state in
                         ("active", "inactive", "failed", "activating", "deactivating",
                          "reloading", "unknown", "")]
                cases += [("inactive", False, True), ("inactive", True, False)]
                for number, (state, exists, credential_exists) in enumerate(cases):
                    with self.subTest(state=state, exists=exists, credential_exists=credential_exists):
                        target = f[0].root / f"copy-{number}"
                        target.mkdir(mode=0o700)
                        trace, runner_args, check_args = [target / n for n in ("trace", "runner-args", "check-args")]
                        allowed = exists and state in ("inactive", "failed")
                        result = subprocess.run(["/bin/sh", "-c", command +
                                                 '\nprobe_status=$?\necho operator-shell-alive:$probe_status\n'],
                            env={"PATH": str(binaries) + os.pathsep + os.defpath,
                                 "TEST_V3_STATE": state, "TEST_UNIT_EXISTS": "1" if exists else "0",
                                 "STUB_TRACE": str(trace), "STUB_RUNNER_ARGS": str(runner_args),
                                 "STUB_CHECK_ARGS": str(check_args), "STUB_EXPECTED_IDENTITY": identity,
                                 "STUB_CREDENTIALS": str(delivered.parent if credential_exists else target),
                                 "STUB_STATE": str(state_alias),
                                 "STUB_RUNTIME": str(target)}, capture_output=True, text=True)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        events = ["systemctl:cat"] + (["systemctl:is-active"] if exists else [])
                        if allowed:
                            events += [f"systemd-run:{identity}", f"install:{identity}"]
                        if allowed and credential_exists:
                            events += [f"check:{identity}"]
                            self.assertEqual(result.stdout.strip(), "check-started\noperator-shell-alive:0")
                            self.assertEqual(result.stderr, "")
                            argv = json.loads(runner_args.read_text())
                            for required in ("--collect", "--pipe", "--wait", "RuntimeDirectoryMode=0700",
                                             "RuntimeDirectory=farbspiel-v3", "TimeoutStopSec=8min",
                                             "LoadCredential=ha-authority:/path/to/protected/ha-authority",
                                             "Environment=PATH=/run/current-system/sw/bin:/usr/bin:/bin"):
                                self.assertIn(required, argv)
                            if dynamic:
                                for required in ("DynamicUser=yes", "User=<service-user>",
                                                 "StateDirectory=<state-name>", "StateDirectoryMode=<state-mode>"):
                                    self.assertIn(required, argv)
                                self.assertFalse(any(a.startswith(("--uid=", "--gid=")) for a in argv))
                            else:
                                self.assertIn("--uid=lightycon", argv)
                                self.assertIn("--gid=lightycon", argv)
                            self.assertEqual(argv[argv.index("/bin/sh") + 1:], ["-eu", "-c", operator_argv[4]])
                            state_path = str(managed / "v3") if dynamic else "/path/to/private/v3-state"
                            self.assertEqual(json.loads(check_args.read_text()), [
                                "/opt/lightycon/scripts/ha-route-check.py", "--config", "/path/to/private/v3-runtime.json",
                                "--state-directory", state_path, "--light", "reference-light", "--hold", "3"])
                            copied = target / "ha-authority"
                            check.v3.PrivateFile(copied).check(readonly=True)
                            self.assertEqual(copied.stat().st_mode & 0o777, 0o600)
                            transport = ha.HAHTTPTransport(token_file=copied, socket_factory=f[4].connect)
                            self.assertEqual(transport.http("GET", "/api/", None, 3).status, 200)
                            f[1]["credential_file"] = str(copied)
                        elif allowed:
                            self.assertRegex(result.stdout.strip(), r"^operator-shell-alive:[1-9][0-9]*$")
                            self.assertFalse(check_args.exists())
                            self.assertFalse((target / "ha-authority").exists())
                        else:
                            self.assertEqual(result.stdout.strip(), "operator-shell-alive:2")
                            self.assertEqual(result.stderr.strip(), "stop v3 first" if exists else "unknown unit")
                            self.assertFalse(runner_args.exists())
                            self.assertFalse((target / "ha-authority").exists())
                        self.assertEqual(trace.read_text().splitlines(), events)
                output, code = self.run_check(f)
                self.assertEqual((output["verdict"], code), ("passed", 0), output)

    def test_readme_explains_initially_off_and_worst_case_changed_time(self):
        readme = (Path(__file__).resolve().parents[1] / "README.md").read_text()
        section = readme.split("### One-shot HA route check", 1)[1].split("## Test", 1)[0]
        for required in ("initially off", "hold + 302 seconds", "five-second"):
            with self.subTest(required=required):
                self.assertIn(required, section)
        with self.fixture() as f:
            writes = []
            def record(method, path, body):
                if method == "POST":
                    writes.append(f[2]().mono)
            f[3].before = record
            output, code = self.run_check(f)
            self.assertEqual(code, 0, output)
            self.assertAlmostEqual(writes[1] - writes[0], 10)
            self.assertAlmostEqual(f[2]().mono - writes[1], 4.5)

    def test_readme_and_pre_write_signal_report_refused_exit_two(self):
        for number in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=number), self.fixture() as f:
                stop = check.threading.Event()
                def interrupted(method, path, body):
                    if method == "GET" and path.startswith("/api/states/"):
                        stop.signal = number
                f[3].before = interrupted
                output, code = self.run_check(f, stop=stop)
                self.assertEqual((output["verdict"], code), ("refused", 2), output)
                self.assertEqual(output["steps"][-1]["message"], "interrupted-before-write")
                self.assertEqual(f[3].calls, [])
        readme = (Path(__file__).resolve().parents[1] / "README.md").read_text()
        exit_codes = " ".join(readme.split("Exit codes:", 1)[1].split("## Test", 1)[0].split())
        self.assertRegex(exit_codes, r"signal before the first write.*?`refused`.*?exit `2`.*?`interrupted-before-write`")

    def test_restore_readback_failure_is_reported(self):
        with self.fixture() as f:
            def change(method, path, body):
                if method == "POST" and len(f[3].calls) == 2:
                    f[3].state(0, brightness=123)
            f[3].after = change
            output, code = self.run_check(f)
            self.assertEqual((output["verdict"], code), ("failed", 1), output)
            self.assertEqual(output["steps"][-1]["message"], "restore-not-confirmed")
            self.assertEqual(len([s for s in output["steps"] if s["step"] == "restore-readback"]), 2)
            self.assertIn("lamp may still show the look", output["message"])

    def test_restore_readback_retries_503_and_observes_delayed_echo_once(self):
        for failure in ("503", "stale"):
            for failures in (1, 2):
                with self.subTest(failure=failure, failures=failures), self.fixture() as f:
                    core = f[3]
                    original = core.http
                    attempts, backoffs = [], []
                    def transient(method, path, body, timeout):
                        if (method == "GET" and path.startswith("/api/states/")
                                and len(core.calls) == 2 and len(attempts) < failures):
                            attempts.append(True)
                            if failure == "503":
                                return ha.HTTPReply(503)
                            reply = original(method, path, body, timeout)
                            reply.value["attributes"]["brightness"] = 26
                            return reply
                        return original(method, path, body, timeout)
                    def wait(seconds):
                        if seconds == .5:
                            backoffs.append(seconds)
                        f[2].advance(seconds)
                    core.http = transient
                    output, code = self.run_check(f, wait=wait)
                    rows = [s for s in output["steps"] if s["step"] == "restore-readback"]
                    self.assertEqual(len(rows), 2, output)
                    self.assertEqual(len(core.calls), 2)
                    self.assertEqual(core._states[core._entities[0]]["attributes"]["brightness"], 204)
                    if failure == "503":
                        self.assertEqual([s["attempt"] for s in rows], [1, 2])
                        self.assertEqual(rows[0]["error"], "device-unreachable")
                        self.assertEqual(rows[0]["retry"], "scheduled")
                        self.assertEqual(backoffs, [.5])
                    if failures == 1:
                        self.assertEqual((output["verdict"], code), ("passed", 0), output)
                        self.assertNotIn("message", output)
                    else:
                        self.assertEqual((output["verdict"], code), ("failed", 1), output)
                        self.assertIn("lamp may still show the look", output["message"])
                        if failure == "503":
                            self.assertEqual(rows[1]["retry"], "exhausted")

    def test_multiple_entities_restore_their_individual_snapshots(self):
        with self.fixture(count=2) as f:
            f[3].state(1, brightness=51, hs_color=[125, 70])
            f[3].availability(1, "off")
            original = deepcopy(f[3]._states)
            output, code = self.run_check(f)
            self.assertEqual((output["verdict"], code), ("passed", 0), output)
            self.assertEqual(len(f[3].calls), 4)
            for entity, state in original.items():
                self.assertEqual(check.control(f[3]._states[entity]), check.control(state))

    def test_signal_and_foreign_change_during_hold_do_not_restore(self):
        with self.fixture() as f:
            stop = check.threading.Event()
            def hold(seconds):
                stop.set()
                f[3].state(0, brightness=123)
                f[2].advance(.1)
            output, code = self.run_check(f, stop=stop, wait=hold)
            self.assertEqual((output["verdict"], code), ("changed-by-someone-else", 3), output)
            self.assertEqual(len(f[3].calls), 1)

    def test_ambiguous_apply_retains_quarantine_and_does_not_restore(self):
        with self.fixture() as f:
            original = f[3].http
            def ambiguous(method, path, body, timeout):
                reply = original(method, path, body, timeout)
                if method == "POST":
                    return ha.HTTPReply(503)
                return reply
            f[3].http = ambiguous
            output, code = self.run_check(f)
            self.assertEqual((output["verdict"], code), ("failed", 1), output)
            self.assertEqual(len(f[3].calls), 1)
            apply = next(s for s in output["steps"] if s["step"] == "apply")
            self.assertEqual(apply["outcome"], "uncertain")
            self.assertFalse(any(s["step"] == "restore" for s in output["steps"]))
            journal = json.loads((f[0].state / "lights/probe/routes/ha/recovery.json").read_text())
            self.assertTrue(journal["quarantined"])
            self.assertTrue(journal["pending"])

    def test_cleanup_failure_cannot_report_success(self):
        with self.fixture() as f:
            forget = check.OnceTransport.forget
            def failed(transport):
                forget(transport)
                raise RuntimeError("synthetic-private-diagnostic")
            with patch.object(check.OnceTransport, "forget", failed):
                output, code = self.run_check(f)
            self.assertEqual((output["verdict"], code), ("failed", 1), output)
            self.assertEqual(output["steps"][-1]["message"], "cleanup-failed")
            self.assertNotIn("synthetic-private-diagnostic", json.dumps(output))

    def test_cli_errors_do_not_echo_arbitrary_arguments(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = check.main(["--hold", "http://192.0.2.1/light.private"])
        self.assertEqual(code, 2)
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(len(stdout.getvalue().splitlines()), 1)
        self.assertNotIn("192.0.2.1", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
