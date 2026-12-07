"""Private GET-only panel readout through the actual stopped-runtime seam."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
import fcntl
import importlib
import io
import json
import logging
import os
from pathlib import Path
import stat
import subprocess
import sys
import unittest
from unittest.mock import patch

from service import nanoleaf_orientation_check as orientation
from service import nanoleaf_panel_readout as readout
from service import v3_runtime as v3
from service.adapters import nanoleaf as nl
from test_nanoleaf_first_panels import PanelFixture


class PanelReadoutTests(PanelFixture, unittest.TestCase):
    def args(self):
        return argparse.Namespace(config=str(self.files.path), light="probe",
            state_directory=str(self.files.state), output=str(self.files.root / "panels.json"))

    def run_readout(self, args=None):
        self.files.write()
        return readout.execute(args or self.args(), environ={}, clock=self.clock,
                               wait=self.clock.advance, transport_factory=self.transport)

    def assert_get_only(self):
        self.assertEqual(self.fake.auth_requests, 0)
        self.assertEqual(self.fake.commands, [])
        self.assertTrue(all(method == "GET" and resource in ("/state", "/panelLayout")
                            for method, resource, _ in self.fake.requests))

    def test_zero_and_unconfirmed_ninety_read_raw_membership_without_verified_flags(self):
        self.prepared()
        for angle in (0, 90, 45):
            with self.subTest(angle=angle):
                self.fake.layout["globalOrientation"]["value"] = angle
                args = self.args()
                args.output = str(self.files.root / f"panels-{angle}.json")
                # The public orientation projection must never be needed.
                with patch.object(nl.NanoleafAdapter, "read_layout", side_effect=AssertionError("projection hidden")):
                    result, code = self.run_readout(args)
                rotation = str(angle) if angle != 45 else "other"
                self.assertEqual((result, code), (dict(emitting=2, accessory=0, unknown=0,
                    rotation=rotation, shapes_supported=True), 0))
                path = Path(args.output)
                self.assertEqual(json.loads(path.read_bytes()), dict(panels=[11, 12], rotation=rotation))
                info = path.stat()
                self.assertEqual((stat.S_IMODE(info.st_mode), info.st_nlink), (0o600, 1))
                encoded = json.dumps(result)
                for private in ("11", "12", "panel:", "127.0.0.1", "synthetic", str(self.files.root)):
                    self.assertNotIn(private, encoded)
                self.assert_get_only()
        self.assertEqual([r[:2] for r in self.fake.requests], [("GET", "/state"), ("GET", "/panelLayout")] * 3)

    def test_accessories_unknown_and_unsupported_shapes_are_counted_without_inventing_ids(self):
        self.prepared()
        self.fake.layout["layout"]["positionData"].extend([
            dict(panelId=97, x=200, y=0, o=0, shapeType=12),
            dict(panelId=98, x=300, y=0, o=0, shapeType=65535)])
        self.fake.layout["layout"]["numPanels"] = 4
        result, code = self.run_readout()
        self.assertEqual((result, code), (dict(emitting=2, accessory=1, unknown=1,
            rotation="0", shapes_supported=False), 0))
        self.assertEqual(json.loads(Path(self.args().output).read_bytes()), dict(panels=[11, 12], rotation="0"))
        self.assert_get_only()

    def test_non_direct_non_nanoleaf_listed_and_missing_light_refuse_before_io(self):
        for mode, word in (("ha", "not-direct"), ("kind", "not-nanoleaf"),
                           ("listed", "listed-only"), ("missing", "light-not-configured")):
            with self.subTest(mode=mode):
                args = self.args()
                self.row.update(kind="nanoleaf", route="direct", listed_only=False)
                if mode == "ha":
                    self.row["route"] = "ha"
                elif mode == "kind":
                    self.row["kind"] = "wled"
                    self.row["routes"][1]["ha"]["profile"] = "wled"
                elif mode == "listed":
                    self.row["listed_only"] = True
                else:
                    args.light = "private-unconfigured-input"
                    self.row["routes"][1]["ha"]["profile"] = "nanoleaf"
                result, code = self.run_readout(args)
                self.assertEqual((result, code), (dict(error=word), 2))
                self.assertEqual(self.fake.requests, [])
                self.assertFalse(Path(args.output).exists())
                self.assertEqual(list(self.files.state.iterdir()), [])

    def test_unpaired_with_deployment_source_never_falls_back_or_creates_binding(self):
        source = self.files.root / "deployment-authority"
        source.write_bytes(b"synthetic-fixture-only")
        source.chmod(0o600)
        self.row["routes"][0]["credential_file"] = str(source)
        result, code = self.run_readout()
        self.assertEqual((result, code), (dict(error="not-paired"), 2))
        self.assertFalse(self.manifest.exists())
        self.assertEqual(self.fake.requests, [])
        self.assert_get_only()

    def test_stored_authority_only_and_authority_custody_refusals(self):
        self.prepared()
        original = self.authority.read_bytes()
        source = self.files.root / "deployment-authority"
        source.write_bytes(b"different-synthetic-authority")
        source.chmod(0o600)
        self.row["routes"][0]["credential_file"] = str(source)
        result, code = self.run_readout()
        self.assertEqual(code, 0, result)
        self.assertEqual(self.authority.read_bytes(), original)
        for mode in ("invalid", "mode", "symlink", "hardlink"):
            with self.subTest(mode=mode):
                args = self.args()
                args.output = str(self.files.root / f"refusal-{mode}.json")
                stored = self.authority
                if mode == "invalid":
                    stored.write_bytes(b"not a credential")
                elif mode == "mode":
                    stored.chmod(0o644)
                else:
                    other = stored.with_name("other-authority")
                    if mode == "symlink":
                        stored.rename(other)
                        stored.symlink_to(other)
                    else:
                        os.link(stored, other)
                before = list(self.fake.requests)
                result, code = self.run_readout(args)
                self.assertEqual(code, 2, result)
                self.assertFalse(Path(args.output).exists())
                self.assertEqual(self.fake.requests, before)
                if mode == "invalid":
                    self.authority.write_bytes(original)
                elif mode == "mode":
                    self.authority.chmod(0o600)
                elif mode == "symlink":
                    stored.unlink()
                    other.rename(stored)
                else:
                    other.unlink()
        self.assert_get_only()

    def test_first_membership_refuses_in_both_tools_without_writing_manifest(self):
        self.prepared()
        self.membership()
        before = self.snapshot()
        result, code = self.run_readout()
        self.assertEqual((result, code), (dict(error="binding-mismatch"), 2))
        args = self.args()
        args.hold = 20
        result, code = orientation.execute(args, environ={}, clock=self.clock, wait=self.clock.advance,
                                            transport_factory=self.transport)
        self.assertEqual(code, 2, result)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.fake.requests, [])
        self.assertFalse(Path(args.output).exists())

    def test_quarantine_and_non_idle_ha_refuse_before_gets(self):
        self.prepared()
        v3._atomic(self.direct, {})
        result, code = self.run_readout()
        self.assertEqual((result, code), (dict(error="adapter-quarantined"), 2))
        self.assertEqual(self.fake.requests, [])
        self.assert_get_only()
        value = json.loads(self.ha.read_bytes())
        value.update(epoch=1, quarantined=True)
        v3._atomic(self.ha, value)
        result, code = self.run_readout()
        self.assertEqual((result, code), (dict(error="binding-mismatch"), 2))
        self.assertEqual(self.fake.requests, [])

    def test_runtime_lock_and_unsafe_lock_refuse_before_gets(self):
        self.prepared()
        lock = self.files.state / "runtime.lock"
        lock.touch(mode=0o600)
        with lock.open("r+") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result, code = self.run_readout()
            self.assertEqual((result, code), (dict(error="v3-runtime-must-be-off"), 2))
        lock.chmod(0o644)
        result, code = self.run_readout()
        self.assertEqual((result, code), (dict(error="unsafe-runtime-lock"), 2))
        self.assertEqual(self.fake.requests, [])

    def test_output_exclusive_create_including_race_and_symlink(self):
        self.prepared()
        args = self.args()
        path = Path(args.output)
        path.write_bytes(b"private-existing-output")
        result, code = self.run_readout()
        self.assertEqual((result, code), (dict(error="output-exists"), 2))
        self.assertEqual(path.read_bytes(), b"private-existing-output")
        self.assertEqual(self.fake.requests, [])
        args.output = str(self.files.root / "symlink-output")
        Path(args.output).symlink_to(path)
        result, code = self.run_readout(args)
        self.assertEqual((result, code), (dict(error="operation-failed stage=runtime-build "
                                                "light=- field=runtime check=symlink"), 2))
        self.assertNotIn(str(self.files.root), json.dumps(result))
        self.assertTrue(Path(args.output).is_symlink())
        self.assertEqual(path.read_bytes(), b"private-existing-output")
        args.output = str(self.files.root / "racing-output")
        def race(method, resource):
            if resource == "/panelLayout":
                Path(args.output).write_bytes(b"private-racing-output")
            else:
                self.fake.after = race
        self.fake.after = race
        result, code = self.run_readout(args)
        self.assertEqual((result, code), (dict(error="output-exists"), 2))
        self.assertEqual(Path(args.output).read_bytes(), b"private-racing-output")
        self.assertEqual(list(self.files.root.glob(".pending-*")), [])
        self.assert_get_only()

    def test_bad_output_parent_config_and_state_modes_refuse_before_io(self):
        for surface in ("parent", "config", "state"):
            with self.subTest(surface=surface):
                self.files.write()
                if surface == "parent":
                    path = self.files.root
                    path.chmod(0o755)
                elif surface == "state":
                    path = self.files.state
                    path.chmod(0o755)
                else:
                    path = self.files.path
                    path.chmod(0o644)
                result, code = readout.execute(self.args(), environ={}, clock=self.clock,
                    wait=self.clock.advance, transport_factory=self.transport)
                self.assertEqual(code, 2, result)
                self.assertEqual(self.fake.requests, [])
                path.chmod(0o600 if surface == "config" else 0o700)

    def test_offline_unauthorized_malformed_and_oversize_layout_never_write_devices_or_output(self):
        self.prepared()
        original = json.loads(json.dumps(self.fake.layout))
        for mode in ("offline", "unauthorized", "invalid-layout", "oversize", "state"):
            with self.subTest(mode=mode):
                self.fake.layout = json.loads(json.dumps(original))
                self.fake.state["on"]["value"] = True
                self.fake.fault = mode if mode in ("offline", "unauthorized") else None
                if mode == "invalid-layout":
                    self.fake.layout["layout"]["positionData"][0]["x"] = "private-invalid-value"
                elif mode == "oversize":
                    self.fake.layout["layout"]["positionData"] *= 130
                elif mode == "state":
                    self.fake.state["on"]["value"] = 1
                result, code = self.run_readout()
                self.assertEqual(code, 2, result)
                self.assertFalse(Path(self.args().output).exists())
                self.assertNotIn("private-invalid-value", json.dumps(result))
                self.assert_get_only()

    def test_cleanup_failure_refuses_without_publishing(self):
        self.prepared()
        close = nl.NanoleafAdapter.close
        def failure(adapter):
            close(adapter)
            raise RuntimeError("private-cleanup-detail")
        with patch.object(nl.NanoleafAdapter, "close", failure):
            result, code = self.run_readout()
        self.assertEqual((result, code), (dict(error="cleanup-failed"), 2))
        self.assertFalse(Path(self.args().output).exists())
        # Journal locks were released even though adapter cleanup failed.
        result, code = self.run_readout()
        self.assertEqual(code, 0, result)
        self.assert_get_only()

    def test_cli_prints_one_value_free_line_and_silences_adapter_warnings(self):
        self.prepared()
        self.files.write()
        execute = readout.execute
        def run(args):
            self.assertTrue(logging.getLogger(nl.__name__).disabled)
            return execute(args, environ={}, clock=self.clock, wait=self.clock.advance,
                           transport_factory=self.transport)
        args = self.args()
        out, err = io.StringIO(), io.StringIO()
        with patch.object(readout, "execute", side_effect=run), redirect_stdout(out), redirect_stderr(err):
            code = readout.main(["--config", args.config, "--light", "probe", "--output", args.output,
                                  "--state-directory", args.state_directory])
        self.assertEqual(code, 0)
        self.assertEqual(len(out.getvalue().splitlines()), 1)
        self.assertEqual(json.loads(out.getvalue()), dict(emitting=2, accessory=0, unknown=0,
            rotation="0", shapes_supported=True))
        self.assertEqual(err.getvalue(), "")
        self.assert_get_only()

    def test_cli_argument_refusals_script_cwd_and_import_without_io(self):
        for argv in ([], ["--unknown", "private-argument"]):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = readout.main(argv)
            self.assertEqual((json.loads(out.getvalue()), code), (dict(error="invalid-arguments"), 2))
            self.assertEqual(len(out.getvalue().splitlines()), 1)
            self.assertEqual(err.getvalue(), "")
        script = Path(__file__).resolve().parents[1] / "scripts/nanoleaf-panel-readout.py"
        result = subprocess.run([sys.executable, str(script)], cwd="/", capture_output=True, text=True)
        self.assertEqual((json.loads(result.stdout), result.returncode), (dict(error="invalid-arguments"), 2))
        self.assertEqual(result.stderr, "")
        with patch.object(v3, "load_config", side_effect=AssertionError("import I/O")):
            importlib.reload(readout)
        self.assertEqual(self.fake.requests, [])


if __name__ == "__main__":
    unittest.main()
