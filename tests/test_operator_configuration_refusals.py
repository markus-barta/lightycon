"""Configuration diagnostics from all four tools; synthetic files, no sockets."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from service import ha_route_check, hue_binding_readout
from service import nanoleaf_orientation_check, nanoleaf_panel_readout
from service import v3_runtime as v3
from test_v3_runtime import Clock, Files, light


class ConfigurationRefusalCases:
    def setUp(self):
        self.files, self.clock = Files(), Clock()
        self.addCleanup(self.files.close)
        self.target = light("probe", self.kind, index=3)
        self.other = light("other", "nanoleaf", index=4)
        self.files.value["lights"] = [light(listed=True), self.target, self.other]
        self.files.write()
        # Prove the unmodified inventory is valid without building adapters.
        v3.load_config(self.files.environ)
        self.args = argparse.Namespace(config=str(self.files.path), light="probe", hold=1,
            state_directory=str(self.files.state), credential_name="ha-authority",
            output=str(self.files.root / "candidate.json"))
        self.transport = Mock(side_effect=AssertionError("fake only; configuration must refuse first"))
        sockets = patch("socket.socket", side_effect=AssertionError("no device sockets"))
        sockets.start()
        self.addCleanup(sockets.stop)

    def assert_refusal(self, stage, field, check, *, light_id="-", environ=None):
        expected = f"{self.prefix} stage={stage} light={light_id} field={field} check={check}"
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result, code = self.tool.execute(self.args, environ=environ or {}, clock=self.clock,
                wait=self.clock.advance, transport_factory=self.transport)
        self.assertEqual(code, 2, result)
        if self.tool in (ha_route_check, nanoleaf_orientation_check):
            self.assertEqual(result["verdict"], "refused")
            configuration, refusal = result["steps"]
            self.assertEqual(configuration, dict(step="configuration", outcome="failed",
                                                 message=expected, seconds=0))
            self.assertEqual(refusal, dict(step="result", outcome="refused", message=expected))
            self.assertIsNone(result["light"])
        else:
            self.assertEqual(result, dict(error=expected))
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))
        encoded = json.dumps(result)
        for private in (str(self.files.root), self.args.config, self.args.state_directory,
                        self.args.output, "127.0.0.1", "Reference probe", "output-probe",
                        "private-fixture-value", "private-fixture-exception", "invalid/id"):
            self.assertNotIn(private, encoded)
        self.transport.assert_not_called()
        self.assertFalse(Path(self.args.output).exists())
        self.assertEqual(list(self.files.state.iterdir()), [])

    def test_missing_config(self):
        self.args.config = str(self.files.root / "missing-private-fixture-value.json")
        self.assert_refusal("config-file", v3.CONFIG, "missing")

    def test_config_owned_by_another_uid(self):
        original = Path.lstat
        def metadata(path, *args, **kwargs):
            info = original(path, *args, **kwargs)
            if path == self.files.path:
                fields = list(info)
                fields[4] = os.getuid() + 1
                return os.stat_result(fields)
            return info
        with patch.object(Path, "lstat", metadata):
            self.assert_refusal("config-file", v3.CONFIG, "owner")

    def test_config_mode_0644(self):
        self.files.path.chmod(0o644)
        self.assert_refusal("config-file", v3.CONFIG, "mode")

    def test_symlinked_config(self):
        link = self.files.root / "linked-private-fixture-value.json"
        link.symlink_to(self.files.path)
        self.args.config = str(link)
        self.assert_refusal("config-file", v3.CONFIG, "symlink")

    def test_v2_and_v3_share_state_directory(self):
        self.assert_refusal("state-dir", v3.STATE, "invalid",
                            environ={"FARBSPIEL_STATE_DIRECTORY": str(self.files.state)})

    def test_missing_state_directory(self):
        self.args.state_directory = str(self.files.root / "missing-private-fixture-value")
        self.assert_refusal("state-dir", v3.STATE, "missing")

    def test_unsafe_credential_on_non_target_light(self):
        authority = self.files.root / "private-fixture-value-authority"
        authority.write_bytes(b"private-fixture-value")
        authority.chmod(0o644)
        self.other["credential_file"] = str(authority)
        self.files.write()
        self.assert_refusal("credential", "credential_file", "mode", light_id="other")

    def test_invalid_public_light_id_is_hidden(self):
        self.target["id"] = "invalid/id"
        self.files.write()
        self.assert_refusal("light", "id", "invalid")

    def test_unknown_private_field_and_value_are_hidden(self):
        self.target["private-fixture-value"] = "private-fixture-value"
        self.files.write()
        self.assert_refusal("light", "light", "invalid", light_id="probe")

    def test_underlying_exception_text_is_hidden(self):
        original = os.open
        def opened(path, *args, **kwargs):
            if os.fspath(path) == str(self.files.path):
                raise PermissionError("private-fixture-exception", "private-fixture-value")
            return original(path, *args, **kwargs)
        with patch.object(os, "open", opened):
            self.assert_refusal("config-file", v3.CONFIG, "access")

    def test_cli_prints_one_value_free_json_line(self):
        missing = str(self.files.root / "missing-private-fixture-value.json")
        out, err = io.StringIO(), io.StringIO()
        argv = ["--config", missing, "--light", "probe",
                "--state-directory", str(self.files.state)]
        if self.tool in (ha_route_check, nanoleaf_orientation_check):
            argv += ["--hold", "1"]
        else:
            argv += ["--output", self.args.output]
        with patch.dict(os.environ, {}, clear=True), redirect_stdout(out), redirect_stderr(err):
            code = self.tool.main(argv)
        self.assertEqual(code, 2)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(len(out.getvalue().splitlines()), 1)
        result = json.loads(out.getvalue())
        expected = (f"{self.prefix} stage=config-file light=- "
                    "field=FARBSPIEL_V3_CONFIG_FILE check=missing")
        if "steps" in result:
            self.assertEqual([row["message"] for row in result["steps"]], [expected, expected])
        else:
            self.assertEqual(result, dict(error=expected))
        self.assertNotIn(str(self.files.root), out.getvalue())


class HARouteConfigurationTests(ConfigurationRefusalCases, unittest.TestCase):
    tool, kind, prefix = ha_route_check, "nanoleaf", "invalid v3 configuration"


class OrientationConfigurationTests(ConfigurationRefusalCases, unittest.TestCase):
    tool, kind, prefix = nanoleaf_orientation_check, "nanoleaf", "operation-failed"


class PanelReadoutConfigurationTests(ConfigurationRefusalCases, unittest.TestCase):
    tool, kind, prefix = nanoleaf_panel_readout, "nanoleaf", "operation-failed"


class HueReadoutConfigurationTests(ConfigurationRefusalCases, unittest.TestCase):
    tool, kind, prefix = hue_binding_readout, "hue", "operation-failed"
