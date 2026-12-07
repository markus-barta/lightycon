"""Exact value-free process startup diagnostics, using private temporary fakes."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import errno
import os
from pathlib import Path
import traceback
import unittest
from unittest.mock import patch

from service import farbspiel, v3_runtime as v3
from test_v3_runtime import Files


class StartupDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.files = Files()
        self.addCleanup(self.files.close)
        self.recovery = self.files.root / "synthetic-private-recovery"
        self.recovery.write_text('{"synthetic-private-token":"synthetic-private-value"}')
        self.recovery.chmod(0o600)
        self.files.value["lights"][0]["options"] = dict(pendant_recovery_file=str(self.recovery))
        for name in ("socket", "create_connection", "getaddrinfo"):
            self.enterContext(patch("socket." + name, side_effect=AssertionError("offline boundary")))
        self.enterContext(patch.object(farbspiel, "load_page", side_effect=AssertionError("startup must refuse")))

    def refusal(self, stage, light, field, check, *, write=True, environ=None):
        if write:
            self.files.write()
        stderr, stdout = StringIO(), StringIO()
        with patch.dict(os.environ, self.files.environ if environ is None else environ, clear=True), \
                redirect_stderr(stderr), redirect_stdout(stdout):
            self.assertEqual(farbspiel.main(), 1)
        output = stdout.getvalue() + stderr.getvalue()
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "farbspiel: startup failed: configuration "
                         f"stage={stage} light={light} field={field} check={check}\n")
        # Grep-style checks cover paths, addresses, MACs, entities, tokens,
        # unknown keys, raw values and exception text in every refusal test.
        self.assertNotRegex(output, r"/|(?:\d{1,3}\.){3}\d{1,3}|(?:[0-9a-f]{2}:){5}[0-9a-f]{2}|light\.")
        for private in (str(self.files.root), str(self.recovery), "synthetic-private",
                        "127.0.0.1", "02:00:00:00:00:01", "Reference pendant", "bad-request"):
            self.assertNotIn(private, output)
        self.assertEqual(len(output.splitlines()), 1)

    def test_symlinked_pendant_recovery_parent(self):
        linked = self.files.root / "synthetic-private-link"
        linked.symlink_to(self.files.root, target_is_directory=True)
        self.files.value["lights"][0]["options"]["pendant_recovery_file"] = str(linked / self.recovery.name)
        self.refusal("option", "pendant", "pendant_recovery_file", "symlink")

    def test_wrong_recovery_mode(self):
        self.recovery.chmod(0o644)
        self.refusal("option", "pendant", "pendant_recovery_file", "mode")

    def test_wrong_recovery_owner_simulated(self):
        original = Path.lstat
        def foreign_owner(path, *args, **kwargs):
            info = original(path, *args, **kwargs)
            if path == self.recovery:
                fields = list(info)
                fields[4] = os.getuid() + 1
                return os.stat_result(fields)
            return info
        with patch.object(Path, "lstat", foreign_owner):
            self.refusal("option", "pendant", "pendant_recovery_file", "owner")

    def test_missing_recovery_file(self):
        self.files.value["lights"][0]["options"]["pendant_recovery_file"] = str(self.files.root / "synthetic-private-missing")
        self.refusal("option", "pendant", "pendant_recovery_file", "missing")

    def test_recovery_symlink_links_type_and_size_checks(self):
        linked = self.files.root / "synthetic-private-linked-file"
        linked.symlink_to(self.recovery)
        hardlinked = self.files.root / "synthetic-private-hardlink"
        os.link(self.recovery, hardlinked)
        empty = self.files.root / "synthetic-private-empty"
        empty.touch(mode=0o600)
        for path, check in ((linked, "symlink"), (hardlinked, "links"),
                            (self.files.state, "type"), (empty, "size")):
            with self.subTest(check=check):
                self.files.value["lights"][0]["options"]["pendant_recovery_file"] = str(path)
                self.refusal("option", "pendant", "pendant_recovery_file", check)

    def test_bad_json(self):
        self.files.write(raw=b'{"synthetic-private-token":"synthetic-private-value",')
        self.refusal("config-json", "-", "lights", "invalid", write=False)

    def test_unknown_keys_never_become_field_names(self):
        for target, stage, light, field in ((self.files.value, "config-json", "-", "lights"),
                (self.files.value["lights"][0], "light", "pendant", "light"),
                (self.files.value["lights"][0]["options"], "option", "pendant", "options")):
            with self.subTest(stage=stage):
                target["synthetic-private-token"] = "synthetic-private-value"
                try:
                    self.refusal(stage, light, field, "invalid")
                finally:
                    target.pop("synthetic-private-token")

    def test_adapter_builder_refusal_has_its_public_light_id(self):
        from service.adapters import pendant
        self.files.value["lights"][0]["listed_only"] = False
        with patch.object(pendant, "build_runtime_adapter", side_effect=v3.AdapterError("bad-request")) as builder:
            self.refusal("runtime-build", "pendant", "adapter", "adapter-refused")
        builder.assert_called_once()
        self.assertFalse((self.files.state / "lights/pendant").exists())

    def test_builder_exception_text_is_not_logged(self):
        from service.adapters import pendant
        self.files.value["lights"][0]["listed_only"] = False
        with patch.object(pendant, "build_runtime_adapter", side_effect=ValueError(
                "synthetic-private-token /synthetic-private-path 192.0.2.1 light.synthetic-private-entity")):
            self.refusal("runtime-build", "pendant", "adapter", "invalid")

    def test_builtin_builder_refusal_has_its_public_light_id(self):
        with patch.object(v3.AdapterFactory, "wled", side_effect=v3.AdapterError("bad-request")) as builder:
            self.refusal("runtime-build", "strip", "adapter", "adapter-refused")
        builder.assert_called_once()

    def test_runtime_construction_preserves_lock_refusal(self):
        lock = self.files.state / "runtime.lock"
        lock.touch(mode=0o644)
        lock.chmod(0o644)
        self.refusal("runtime-build", "-", "runtime.lock", "mode")

    def test_held_runtime_lock_reports_busy_before_state_work(self):
        lock = self.files.state / "runtime.lock"
        lock.touch(mode=0o600)
        with lock.open("r+") as held:
            v3.fcntl.flock(held.fileno(), v3.fcntl.LOCK_EX | v3.fcntl.LOCK_NB)
            with patch.object(v3, "_sweep_pending") as sweep:
                self.refusal("runtime-build", "-", "runtime.lock", "busy")
            sweep.assert_not_called()
        self.assertEqual(list(self.files.state.iterdir()), [lock])

    def test_symlinked_runtime_lock_names_its_check_without_touching_target(self):
        target = self.files.root / "synthetic-private-lock-target"
        target.write_bytes(b"synthetic-private-value")
        target.chmod(0o600)
        (self.files.state / "runtime.lock").symlink_to(target)
        with patch.object(v3, "_sweep_pending") as sweep:
            self.refusal("runtime-build", "-", "runtime.lock", "symlink")
        sweep.assert_not_called()
        self.assertEqual(target.read_bytes(), b"synthetic-private-value")

    def test_busy_is_only_would_block_on_runtime_lock(self):
        cases = ((errno.EAGAIN, "busy"), (errno.EWOULDBLOCK, "busy"),
                 (errno.EINPROGRESS, "invalid"), (errno.EALREADY, "invalid"),
                 (None, "invalid"), (errno.EACCES, "access"), (errno.ELOOP, "symlink"))
        for field in ("runtime.lock", "credential_file", "pendant_recovery_file"):
            for number, lock_check in cases:
                for error_type in (OSError, BlockingIOError):
                    with self.subTest(field=field, errno=number, error_type=error_type.__name__):
                        error = error_type(number, "synthetic-private-value")
                        with self.assertRaises(v3.ConfigurationError) as caught:
                            with v3._configuration(field=field):
                                raise error
                        expected = lock_check if field == "runtime.lock" or lock_check != "busy" else "invalid"
                        # Explicit BlockingIOError(EACCES) is not PermissionError.
                        if error_type is BlockingIOError and number == errno.EACCES:
                            expected = "invalid"
                        self.assertEqual((caught.exception.field, caught.exception.check), (field, expected))

    def test_runtime_lock_inprogress_reports_invalid_before_state_work(self):
        with patch.object(v3.fcntl, "flock", side_effect=BlockingIOError(
                errno.EINPROGRESS, "synthetic-private-value")), \
                patch.object(v3, "_sweep_pending") as sweep:
            self.refusal("runtime-build", "-", "runtime.lock", "invalid")
        sweep.assert_not_called()

    def test_permission_errors_report_access_without_guessing_the_cause(self):
        self.files.write()
        original = Path.lstat
        for path, stage, field in ((self.files.state, "state-dir", v3.STATE),
                                  (self.files.path, "config-file", v3.CONFIG)):
            def denied(candidate, *args, **kwargs):
                if candidate == path:
                    raise PermissionError(errno.EACCES, "synthetic-private-search-denied", str(path))
                return original(candidate, *args, **kwargs)
            with self.subTest(stage=stage), patch.object(Path, "lstat", denied):
                self.refusal(stage, "-", field, "access", write=False)

    def test_runtime_lock_permission_error_reports_access(self):
        original = v3.os.open
        def denied(path, *args, **kwargs):
            if path == self.files.state / "runtime.lock":
                raise PermissionError(errno.EACCES, "synthetic-private-owner-denied", str(path))
            return original(path, *args, **kwargs)
        with patch.object(v3.os, "open", denied):
            self.refusal("runtime-build", "-", "runtime.lock", "access")

    def test_configuration_error_message_explains_an_offline_traceback(self):
        self.files.write(raw=b'{"synthetic-private-token":"synthetic-private-value",')
        with self.assertRaises(v3.ConfigurationError) as caught:
            v3.load_config(self.files.environ)
        error = caught.exception
        self.assertEqual(str(error), "invalid v3 configuration field=lights check=invalid")
        self.assertEqual("".join(traceback.format_exception_only(type(error), error)),
                         "service.v3_runtime.ConfigurationError: "
                         "invalid v3 configuration field=lights check=invalid\n")
        self.assertNotIn("synthetic-private", repr(error))
        self.assertTrue(error.__suppress_context__)

    def assert_private_traceback(self, action, field, check):
        # Format in the handler: assertRaises clears the captured traceback.
        try:
            action()
        except v3.ConfigurationError as error:
            output = "".join(traceback.format_exception(type(error), error, error.__traceback__))
            self.assertNotIn(str(self.files.root), output)
            self.assertNotIn("synthetic-private", output)
            self.assertEqual((error.field, error.check), (field, check))
            self.assertIsNone(error.__cause__)
            self.assertIsNone(error.__context__)
            self.assertTrue(error.__suppress_context__)
        else:
            self.fail("configuration was accepted")

    def test_missing_config_full_traceback_is_value_free(self):
        source = dict(self.files.environ, **{v3.CONFIG: str(self.files.root / "synthetic-private-config")})
        self.assert_private_traceback(lambda: v3.load_config(source), v3.CONFIG, "missing")

    def test_missing_recovery_full_traceback_is_value_free(self):
        self.files.value["lights"][0]["options"]["pendant_recovery_file"] = str(
            self.files.root / "synthetic-private-missing")
        self.files.write()
        self.assert_private_traceback(lambda: v3.load_config(self.files.environ), "pendant_recovery_file", "missing")

    def test_bad_json_full_traceback_is_value_free(self):
        self.files.write(raw=b'{"synthetic-private-token":"synthetic-private-value",')
        self.assert_private_traceback(lambda: v3.load_config(self.files.environ), "lights", "invalid")

    def test_binding_mismatch_is_local_and_diagnostic_is_value_free(self):
        self.files.value["lights"][0]["listed_only"] = False
        config = self.files.config()
        original = v3.AdapterFactory.check_other_routes
        def mismatch(factory, row):
            if row.public.adapter.light == "pendant":
                raise v3.BindingMismatch(str(self.files.root / "synthetic-private-binding"))
            return original(factory, row)
        with patch.object(v3.AdapterFactory, "check_other_routes", mismatch), self.assertLogs(v3.LOGGER) as logs:
            runtime = v3.Runtime(config, producer=farbspiel)
        self.addCleanup(runtime.close)
        self.assertEqual([record.getMessage() for record in logs.records],
                         ["v3-private-state-refused light=pendant reason=binding-mismatch"])
        self.assertIs(type(runtime.registry.get("pendant").adapter), v3.InertAdapter)
        self.assertEqual(runtime.registry.get("pendant").adapter.truth().state, "unsupported")
        self.assertIsNot(type(runtime.registry.get("strip").adapter), v3.InertAdapter)
        output = repr((logs.records, runtime.api.status()))
        self.assertNotIn(str(self.files.root), output)
        self.assertNotIn("synthetic-private", output)

    def test_configuration_boundary_clears_explicit_and_implicit_chains(self):
        for explicit in (False, True):
            with self.subTest(explicit=explicit):
                def refuse():
                    with v3._configuration(field="adapter"):
                        try:
                            raise ValueError(str(self.files.root / "synthetic-private-cause"))
                        except ValueError as cause:
                            if explicit:
                                raise v3.ConfigurationError() from cause
                            v3._need(False)
                self.assert_private_traceback(refuse, "adapter", "invalid")

    def test_configuration_error_message_preserves_explicit_labels(self):
        self.recovery.chmod(0o644)
        self.files.write()
        with self.assertRaises(v3.ConfigurationError) as caught:
            v3.load_config(self.files.environ)
        self.assertEqual(str(caught.exception), "invalid v3 configuration "
                         "field=pendant_recovery_file check=mode")

    def test_invalid_id_is_never_logged(self):
        self.files.value["lights"][0]["id"] = "synthetic-private-token\n/192.0.2.1"
        self.refusal("light", "-", "id", "invalid")

    def test_row_validation_names_the_refused_field(self):
        row = self.files.value["lights"][0]
        for field, value, check in (("name", "synthetic-private-value\n", "invalid"),
                ("devices", [], "invalid"), ("physical_outputs", [], "invalid"),
                ("listed_only", "synthetic-private-value", "type")):
            with self.subTest(field=field):
                original = row[field]
                row[field] = value
                try:
                    self.refusal("light", "pendant", field, check)
                finally:
                    row[field] = original

    def test_state_directory_and_config_file_custody(self):
        self.files.state.chmod(0o755)
        self.refusal("state-dir", "-", v3.STATE, "mode")
        self.files.state.chmod(0o700)
        self.files.write()
        self.files.path.chmod(0o644)
        self.refusal("config-file", "-", v3.CONFIG, "mode", write=False)

    def test_missing_environment_setting(self):
        source = dict(self.files.environ)
        source.pop(v3.STATE)
        self.refusal("env", "-", v3.STATE, "missing", environ=source)

    def test_route_and_credential_context(self):
        row = self.files.value["lights"][0]
        row["endpoint"]["port"] = 0
        self.refusal("route", "pendant", "port", "invalid")
        row["endpoint"]["port"] = 1883
        row["listed_only"] = False
        row["credential_file"] = str(self.recovery)
        self.recovery.chmod(0o644)
        self.refusal("credential", "pendant", "credential_file", "mode")

    def test_v2_and_non_configuration_errors_keep_generic_line(self):
        for source in ({}, {v3.SWITCH: "1"}):
            with self.subTest(v3=v3.enabled(source)), patch.dict(os.environ, source, clear=True), \
                    patch.object(farbspiel, "serve", side_effect=RuntimeError("synthetic-private-token")), \
                    redirect_stderr(StringIO()) as output:
                self.assertEqual(farbspiel.main(), 1)
            self.assertEqual(output.getvalue(), "farbspiel: startup failed; check service configuration\n")

    def test_context_is_restored_after_refusal(self):
        self.recovery.chmod(0o644)
        self.refusal("option", "pendant", "pendant_recovery_file", "mode")
        self.recovery.chmod(0o600)
        self.files.write(raw=b'{"synthetic-private-token":')
        self.refusal("config-json", "-", "lights", "invalid", write=False)


if __name__ == "__main__":
    unittest.main()
