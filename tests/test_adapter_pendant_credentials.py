"""Value-free pendant credential refusals over synthetic private files only."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
import os
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from service import farbspiel
from service.adapters import pendant
from service.adapters.base import AdapterError, DispatchContext
from test_adapter_pendant import Fixture


class PendantCredentialTests(unittest.TestCase):
    def refusal(self, f, check):
        errors = []
        with redirect_stderr(StringIO()) as stderr, redirect_stdout(StringIO()) as stdout, \
                self.assertLogs("service.adapters.pendant", level="WARNING") as logs:
            for _ in range(3):  # scheduler retries must not flood the journal
                with self.assertRaises(AdapterError) as caught:
                    f.adapter._start(DispatchContext.from_receipt(f.clock(), lambda: True))
                self.assertEqual(str(caught.exception), "not-paired")
                errors.append(caught.exception)
            result = f.call("refresh", "health")
        self.assertEqual([r.getMessage() for r in logs.records],
                         ["pendant.not-paired check=" + check])
        self.assertEqual([r.levelname for r in logs.records], ["WARNING"])
        self.assertTrue(all(r.exc_info is None and r.stack_info is None for r in logs.records))
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual((result.outcome, result.error), ("not-sent", "not-paired"))
        self.assertEqual(f.mqtt.clients, [])
        truth = f.adapter.truth()
        self.assertEqual((truth.state, truth.connection["blocked"]), ("unpaired", "not-paired"))
        self.assertFalse(truth.paired)
        self.assertFalse(truth.reachable)
        self.assertIsNone(truth.connection["active"])
        self.assertIsNone(f.adapter.observe().direct_health)
        self.assertEqual(f.adapter.owner_intent_truth(), truth)
        public = repr((logs.records, errors, result, f.adapter, f.binding, f.adapter.snapshot(),
                       truth, f.adapter.pendant_snapshot(), f.adapter.events))
        for forbidden in (str(f.directory), "synthetic-fixture", "synthetic-private-exception",
                          "127.0.0.1", "192.0.2.240", "z2m/example"):
            self.assertNotIn(forbidden, public)
        for error in errors:
            self.assertIsNone(error.__cause__)
            self.assertIsNone(error.__context__)

    def test_missing_credential_warns_once_before_library_or_client(self):
        f = Fixture(self)
        f.adapter._binding = replace(f.binding, credential_file=f.directory / "synthetic-private-missing")
        with patch.object(f.mqtt, "Client", side_effect=AssertionError("client must remain inert")):
            self.refusal(f, "missing")

    def test_custody_refusals_warn_once_before_parsing_or_client(self):
        for check in ("file-mode", "parent-mode", "owner", "parent-owner", "symlink", "links", "type", "empty", "size"):
            with self.subTest(check=check):
                f = Fixture(self)
                if check == "file-mode":
                    f.authority.chmod(0o644)
                elif check == "parent-mode":
                    f.directory.chmod(0o755)
                elif check == "symlink":
                    link = f.directory / "synthetic-private-link"
                    link.symlink_to(f.authority)
                    f.adapter._binding = replace(f.binding, credential_file=link)
                elif check == "links":
                    os.link(f.authority, f.directory / "synthetic-private-hardlink")
                elif check == "type":
                    directory = f.directory / "synthetic-private-directory"
                    directory.mkdir(mode=0o700)
                    f.adapter._binding = replace(f.binding, credential_file=directory)
                elif check in ("empty", "size"):
                    f.authority.write_bytes(b"" if check == "empty" else b"x" * 16385)
                original = pendant.os.fstat
                def wrong_owner(fd):
                    info = original(fd)
                    return SimpleNamespace(st_mode=info.st_mode, st_uid=os.geteuid() + 1,
                                           st_nlink=info.st_nlink, st_size=info.st_size)
                with patch.object(farbspiel, "credentials", side_effect=AssertionError("parser must remain inert")):
                    if check == "owner":
                        with patch.object(pendant.os, "fstat", side_effect=wrong_owner):
                            self.refusal(f, "custody")
                    elif check == "parent-owner":
                        with patch.object(pendant.os, "geteuid", return_value=os.geteuid() + 1):
                            self.refusal(f, "custody")
                    else:
                        self.refusal(f, "custody")

    def test_custody_os_error_does_not_log_path_or_exception(self):
        f = Fixture(self)
        with patch.object(pendant.os, "open", side_effect=PermissionError(
                "synthetic-private-exception 192.0.2.240 " + str(f.authority))):
            self.refusal(f, "custody")

    def test_parse_refusals_warn_once_without_legacy_parser_line(self):
        for raw in (b"MQTT_USER=synthetic-fixture-user\n",
                    b'MQTT_USER=synthetic-fixture-user\nMQTT_PASS="synthetic-fixture-secret\n',
                    b"MQTT_USER=synthetic-fixture-user\nMQTT_PASS=\xff\n"):
            with self.subTest(raw=raw):
                f = Fixture(self)
                f.authority.write_bytes(raw)
                self.refusal(f, "parse")

    def test_parse_exception_text_is_not_logged_or_retained_in_error(self):
        f = Fixture(self)
        with patch.object(farbspiel, "credentials", side_effect=ValueError(
                "synthetic-private-exception 192.0.2.240 " + str(f.authority))):
            self.refusal(f, "parse")

    def test_credentials_refuse_before_unreviewed_library_is_checked(self):
        for check in ("missing", "custody", "parse"):
            with self.subTest(check=check):
                f = Fixture(self)
                f.adapter._mqtt_module = None
                if check == "missing":
                    f.adapter._binding = replace(f.binding, credential_file=f.directory / "synthetic-private-missing")
                elif check == "custody":
                    f.authority.chmod(0o644)
                else:
                    f.authority.write_text("MQTT_USER=synthetic-fixture-user\n")
                package = SimpleNamespace(__version__="synthetic-private-exception", client=f.mqtt)
                with patch.dict(sys.modules, {"paho": SimpleNamespace(mqtt=package), "paho.mqtt": package,
                                             "paho.mqtt.client": f.mqtt}):
                    self.refusal(f, check)
                self.assertFalse(f.adapter._mqtt_unsupported)

    def test_repaired_credential_can_validate_after_one_warning(self):
        f = Fixture(self)
        f.authority.chmod(0o644)
        self.refusal(f, "custody")
        f.authority.chmod(0o600)
        with self.assertNoLogs("service.adapters.pendant", level="WARNING"):
            self.assertIsNone(f.call("refresh", "health").error)
        self.assertEqual(f.adapter.truth().state, "ready")
        self.assertIsNone(f.adapter.truth().connection["blocked"])

    def test_credential_warning_rearms_after_successful_parse_before_client_creation(self):
        f = Fixture(self)
        for _ in range(2):
            f.authority.chmod(0o644)
            self.refusal(f, "custody")
            # A different refusal within the same failure episode stays quiet.
            f.authority.chmod(0o600)
            with patch.object(farbspiel, "credentials", side_effect=ValueError()), \
                    self.assertNoLogs("service.adapters.pendant", level="WARNING"):
                for _ in range(3):
                    self.assertEqual(f.call("refresh", "health").error, "not-paired")
            # Successful parsing re-arms the warning even if the next step
            # fails, so this does not depend on a successful broker connection.
            with patch.object(f.mqtt, "Client", side_effect=OSError()), \
                    self.assertNoLogs("service.adapters.pendant", level="WARNING"):
                self.assertEqual(f.call("refresh", "health").error, "device-unreachable")
            self.assertEqual(f.mqtt.clients, [])
        f.authority.chmod(0o644)
        self.refusal(f, "custody")

    def test_refused_restart_clears_previous_pairing_authority(self):
        f = Fixture(self).ready()
        self.assertTrue(f.adapter.truth().paired)
        self.assertTrue(f.adapter._abort())
        f.mqtt.clients.clear()  # count only any incorrectly recreated client
        f.authority.chmod(0o644)
        self.refusal(f, "custody")


if __name__ == "__main__":
    unittest.main()
