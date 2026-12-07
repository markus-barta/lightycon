"""Private runtime policy, epoch recovery, timing and clean shutdown tests."""

from copy import deepcopy
from dataclasses import replace
import json
import os
from pathlib import Path
import stat
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from service import farbspiel
from service import v3_runtime as v3
from service.adapters.base import (ADAPTER_ERRORS, ERROR_STATUS, AdapterError, AdapterSnapshot, DispatchResult, Moment, QuarantineState,
                                    ReconciliationSnapshot, RouteObservation, Support,
                                    capabilities, connection_truth)


def light(lid="pendant", kind="pendant", *, listed=False, route="direct", index=1):
    refs = [{"mac": f"02:00:00:00:00:{index:02x}"}]
    if kind == "pendant":
        refs.append({"mac": "02:00:00:00:01:01"})
    return dict(id=lid, name="Reference " + lid, kind=kind, route=route, devices=refs,
                physical_outputs=["output-" + lid], listed_only=listed,
                endpoint=dict(address="127.0.0.1", port=10000 + index))


class Files:
    def __init__(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="v3-runtime-")
        self.root = Path(self.temporary.name).resolve()
        os.chmod(self.root, 0o700)
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.path = self.root / "config.json"
        self.value = dict(lights=[light(listed=True), light("strip", "wled", index=2)])
        self.environ = {v3.SWITCH: "1", v3.CONFIG: str(self.path), v3.STATE: str(self.state)}

    def write(self, value=None, *, raw=None):
        self.path.write_bytes(raw if raw is not None else json.dumps(self.value if value is None else value).encode())
        os.chmod(self.path, 0o600)

    def config(self, value=None):
        self.write(value)
        return v3.load_config(self.environ)

    def close(self):
        self.temporary.cleanup()


class Clock:
    def __init__(self):
        self.now = 0

    def __call__(self):
        return Moment(1800000000 + self.now, self.now)

    def advance(self, seconds):
        self.now += seconds


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.files = Files()
        self.addCleanup(self.files.close)

    def refusal(self, value):
        self.files.write(raw=json.dumps(value).encode())
        with self.assertRaises(v3.ConfigurationError) as caught:
            v3.load_config(self.files.environ)
        error = caught.exception
        self.assertEqual(str(error), f"invalid v3 configuration field={error.field} check={error.check}")
        self.assertEqual(list(self.files.state.iterdir()), [])

    def test_exact_switch_and_disabled_start_have_no_reads_or_mutations(self):
        for value in (None, "", "0", "true", "yes", "enabled", "01", "1 ", " 1"):
            source = {} if value is None else {v3.SWITCH: value}
            with patch.object(v3, "load_config", side_effect=AssertionError("disabled read")):
                self.assertFalse(v3.enabled(source))
                self.assertIsNone(v3.from_environment(producer=farbspiel, environ=source))
        self.assertTrue(v3.enabled({v3.SWITCH: "1"}))

    def test_valid_config_is_private_and_contains_no_inline_authority(self):
        config = self.files.config()
        self.assertEqual([r.public.adapter.light for r in config.lights], ["pendant", "strip"])
        self.assertNotIn("127.0.0.1", repr(config))
        self.assertNotIn(str(self.files.root), repr(config))
        self.assertNotIn("127.0.0.1", repr(config.lights[1]))
        self.assertEqual(list(self.files.state.iterdir()), [])

    def test_explicit_allowed_hosts_must_equal_producer_policy_before_state_io(self):
        config = self.files.config()
        hosts = frozenset(("lights.example", "lights.example:18080"))
        for producer_hosts in (hosts, tuple(sorted(hosts)), list(sorted(hosts))):
            with patch.object(farbspiel, "ALLOWED_HOSTS", producer_hosts):
                for candidate in (("127.0.0.1",), ("127.0.0.1", "localhost"), (), ("lights.example",),
                                  tuple(hosts) + ("wrong.example",)):
                    with self.subTest(producer_type=type(producer_hosts).__name__, hosts=candidate), \
                            self.assertRaises(v3.ConfigurationError) as caught:
                        v3.Runtime(config, producer=farbspiel, allowed_hosts=candidate)
                    self.assertEqual((caught.exception.field, caught.exception.check), ("allowed_hosts", "host-policy"))
                    self.assertEqual(list(self.files.state.iterdir()), [])

    def test_allowed_hosts_can_match_or_inherit_producer_policy(self):
        hosts = frozenset(("lights.example", "lights.example:18080"))
        for producer_hosts in (hosts, tuple(sorted(hosts)), list(sorted(hosts))):
            for candidate in (None, tuple(sorted(hosts, reverse=True))):
                with self.subTest(producer_type=type(producer_hosts).__name__, explicit=candidate is not None), \
                        patch.object(farbspiel, "ALLOWED_HOSTS", producer_hosts):
                    files = Files()
                    self.addCleanup(files.close)
                    for row in files.value["lights"]:
                        row["listed_only"] = True
                    runtime = v3.Runtime(files.config(), producer=farbspiel, allowed_hosts=candidate)
                    try:
                        self.assertEqual(runtime.api.allowed_hosts, hosts)
                    finally:
                        runtime.close()

    def test_inventory_and_closed_key_refusals(self):
        base = self.files.value
        invalid = [None, [], {}, dict(lights=[]), dict(lights="invalid"), dict(base, token="inline"),
                   dict(lights=[light("strip", "wled")]), dict(lights=base["lights"] * 9),
                   dict(lights=base["lights"] + [deepcopy(base["lights"][1])])]
        mutations = {"id": ["", "UPPER", "../output", "x" * 25, None, True],
            "name": ["", "\n", "\u202e", "x" * 65, None],
            "kind": ["unknown", None, False], "route": ["home-assistant", "auto", None],
            "listed_only": [None, 0, "false"], "house_enabled": [None, 1],
            "devices": [None, [], [{"mac": "02:00:00:00:00:02", "room": "unknown"}],
                        [{"mac": "02:00:00:00:00:02"}] * 2, [{"z2m": "reference"}], [{"mac": True}]],
            "physical_outputs": [[], ["same", "same"], [None], [""], None],
            "credential": ["inline"], "credential_file": ["relative", "", None],
            "endpoint": [None, {}, dict(address="127.0.0.1", port=80, token="inline")],
            "options": [None, dict(unknown=True), dict(segments=[]), dict(segments=[0, 0]),
                        dict(segments=[True]), dict(segments=[256]), dict(panels=[1]),
                        dict(verified_canvas=True), dict(orientation_confirmed=True)]}
        for key, values in mutations.items():
            for value in values:
                candidate = deepcopy(base)
                candidate["lights"][1][key] = value
                invalid.append(candidate)
        for value in invalid:
            with self.subTest(case=invalid.index(value)):
                self.refusal(value)
        for key in ("id", "name", "kind", "route", "devices", "physical_outputs", "listed_only"):
            candidate = deepcopy(base)
            candidate["lights"][1].pop(key)
            self.refusal(candidate)
        for key in ("devices", "physical_outputs"):
            candidate = deepcopy(base)
            candidate["lights"][1][key] = deepcopy(candidate["lights"][0][key][:1])
            self.refusal(candidate)

    def test_endpoint_and_json_refusals(self):
        for address in ("localhost", "https://127.0.0.1", "127.0.0.1:80", "::1", "8.8.8.8",
                        "0.0.0.0", "224.0.0.1", "169.254.1.1", "127.000.0.1", "192.0.2.255", None, 2130706433):
            candidate = deepcopy(self.files.value)
            candidate["lights"][1]["endpoint"]["address"] = address
            self.refusal(candidate)
        for port in (0, 65536, 80.0, True, "80", None):
            candidate = deepcopy(self.files.value)
            candidate["lights"][1]["endpoint"]["port"] = port
            self.refusal(candidate)
        for tls in (True, 1, None):
            candidate = deepcopy(self.files.value)
            candidate["lights"][1]["endpoint"]["tls"] = tls
            self.refusal(candidate)
        for raw in (b'{"lights":[],"lights":[]}', b'{"lights":[{"id":"a","id":"b"}]}',
                    b'{"lights":NaN}', b'{"lights":Infinity}', b'{"lights":"\\ud800"}',
                    b"\xff", b" " * (v3.MAX_CONFIG_BYTES + 1)):
            self.files.write(raw=raw)
            with self.assertRaises(v3.ConfigurationError):
                v3.load_config(self.files.environ)

    def test_paths_configuration_custody_and_state_separation(self):
        self.files.write()
        for variable in (v3.CONFIG, v3.STATE):
            for value in ("relative", "", str(self.files.root / ".." / "state")):
                source = dict(self.files.environ, **{variable: value})
                with self.assertRaises(v3.ConfigurationError):
                    v3.load_config(source)
        source = dict(self.files.environ, FARBSPIEL_STATE_DIRECTORY=str(self.files.state))
        with self.assertRaises(v3.ConfigurationError):
            v3.load_config(source)
        for mode in (0o644, 0o660, 0o400, 0o700):
            os.chmod(self.files.path, mode)
            with self.assertRaises(v3.ConfigurationError):
                v3.load_config(self.files.environ)
        os.chmod(self.files.path, 0o600)
        os.chmod(self.files.state, 0o755)
        with self.assertRaises(v3.ConfigurationError):
            v3.load_config(self.files.environ)

    def test_credential_metadata_owner_links_modes_and_no_values_in_errors(self):
        credential = self.files.root / "authority"
        marker = b"synthetic-private-material"
        credential.write_bytes(marker)
        os.chmod(credential, 0o600)
        value = deepcopy(self.files.value)
        row = light("panels", "nanoleaf", index=3)
        row["credential_file"] = str(credential)
        value["lights"].append(row)
        config = self.files.config(value)
        self.assertNotIn(marker.decode(), repr(config))
        original_read = v3.PrivateFile.read
        def guarded_read(source, **kwargs):
            self.assertNotEqual(source.path, credential, "configuration opened credential material")
            return original_read(source, **kwargs)
        with patch.object(v3.PrivateFile, "read", guarded_read):
            self.files.config(value)
        for mode in (0o644, 0o640, 0o660, 0o400):
            row["listed_only"] = False
            os.chmod(credential, mode)
            self.refusal(value)
        os.chmod(credential, 0o600)
        original = Path.lstat
        def foreign_uid(path, *args, **kwargs):
            info = original(path, *args, **kwargs)
            if path == credential:
                fields = list(info)
                fields[4] = os.getuid() + 1
                return os.stat_result(fields)
            return info
        self.files.write(value)
        with patch.object(Path, "lstat", foreign_uid), self.assertRaises(v3.ConfigurationError):
            v3.load_config(self.files.environ)
        symlink = self.files.root / "linked-authority"
        symlink.symlink_to(credential)
        row["credential_file"] = str(symlink)
        self.refusal(value)
        hardlink = self.files.root / "hard-authority"
        os.link(credential, hardlink)
        row["credential_file"] = str(hardlink)
        self.refusal(value)

    def test_reviewed_ha_binding_and_physical_alias_refusals(self):
        row = light("remote", "wled", route="ha", index=3)
        row["ha"] = dict(entities=["light.reference"], reviewed=True, profile="wled", user="reference_user")
        base = dict(lights=[light(), row])
        config = self.files.config(base)
        self.assertTrue(config.lights[1].ha_binding.bound)
        for ha in (None, {},
                   dict(row["ha"], entities=[]), dict(row["ha"], entities=["all"]),
                   dict(row["ha"], entities=["light.reference"] * 2),
                   dict(row["ha"], token="inline")):
            bad = deepcopy(base)
            bad["lights"][1]["ha"] = ha
            self.refusal(bad)
        bad = deepcopy(base)
        duplicate = deepcopy(row)
        duplicate.update(id="alias", devices=[{"mac": "02:00:00:00:00:04"}], physical_outputs=["alias-output"])
        bad["lights"].append(duplicate)
        self.refusal(bad)
        bad = deepcopy(base)
        bad["lights"][1]["endpoint"] = dict(address="192.0.2.10", port=8123)
        self.refusal(bad)  # non-loopback HA requires HTTPS
        bad["lights"][1]["endpoint"]["tls"] = True
        self.files.config(bad)
        bad = deepcopy(base)
        bad["lights"][0].update(route="ha", ha=deepcopy(row["ha"]))
        self.refusal(bad)  # pendant requires two explicit entities


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.files = Files()
        self.addCleanup(self.files.close)

    def test_credentials_are_private_atomic_fenced_and_restart_loadable(self):
        clock = Clock()
        file = self.files.root / "authority"
        custody = v3.CredentialCustody(None, file, "panels", clock)
        self.assertIsNone(custody.load())
        secret = b"synthetic-private-material"
        self.assertFalse(custody("wrong", secret, deadline=3, is_current=lambda: True))
        self.assertFalse(custody("panels", secret, deadline=3, is_current=lambda: False))
        self.assertFalse(file.exists())
        with patch.object(v3.os, "fsync", wraps=os.fsync) as sync:
            self.assertTrue(custody("panels", secret, deadline=3, is_current=lambda: True))
            self.assertEqual(sync.call_count, 2)
        self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
        self.assertEqual(custody.load(), secret)
        clock.advance(4)
        self.assertFalse(custody("panels", b"replacement", deadline=3, is_current=lambda: True))
        self.assertEqual(custody.load(), secret)
        self.assertNotIn(secret.decode(), repr(custody))

    def test_journal_restart_lock_missing_record_and_durability(self):
        path = self.files.root / "recovery.json"
        journal = v3.Journal(path, fresh=True)
        self.assertIsNone(journal.load())
        with self.assertRaises(Exception):
            v3.Journal(path)
        journal.save(dict(epoch=3, pending=[1], k=2))
        journal.close()
        restored = v3.Journal(path)
        self.assertEqual(restored.load(), dict(epoch=3, pending=[1], k=2))
        restored.close()
        with self.assertRaises(Exception):
            v3.Journal(self.files.root / "missing.json")
        path.write_text("corrupt")
        with self.assertRaises(Exception):
            v3.Journal(path)

    def test_deadline_journal_save_is_bounded_and_close_flushes_retained_work(self):
        path = self.files.root / "deadline-recovery.json"
        journal = v3.Journal(path, fresh=True)
        entered, release = threading.Event(), threading.Event()
        atomic = v3._atomic
        def delayed(*args, **kwargs):
            entered.set()
            release.wait(2)
            return atomic(*args, **kwargs)
        import time
        try:
            with patch.object(v3, "_atomic", delayed):
                before = time.monotonic()
                with self.assertRaises(v3.AdapterError):
                    journal.save(dict(epoch=1), deadline=before + .03)
                self.assertLess(time.monotonic() - before, .5)
                self.assertTrue(entered.is_set())
                release.set()
                journal.close()
            restored = v3.Journal(path)
            self.assertIsNone(restored.load())  # expired staging never commits
            restored.close()
        finally:
            release.set()
            journal.close()

    def test_store_callback_inherits_receipt_deadline_without_restarting_it(self):
        import time
        path = self.files.root / "receipt-recovery.json"
        deadline = time.monotonic() + .03
        journal = v3.Journal(path, fresh=True, default_context=lambda: (deadline, time.monotonic))
        self.addCleanup(journal.close)
        atomic = v3._atomic
        release = threading.Event()
        def delayed(*args, **kwargs):
            release.wait(1)
            return atomic(*args, **kwargs)
        try:
            with patch.object(v3, "_atomic", delayed):
                before = time.monotonic()
                with self.assertRaises(v3.AdapterError):
                    journal.save(dict(epoch=1))  # adapter store protocol has no context kwarg
                self.assertLess(time.monotonic() - before, .5)
                release.set()
                journal.close()
            self.assertIsNone(journal.load())
        finally:
            release.set()


class ObservedAdapter(v3.InertAdapter):
    def __init__(self, config, clock):
        super().__init__(config, clock=clock)
        self.observation = RouteObservation(selected="direct", direct_paired=True, direct_health=0)
        self.calls, self.quarantine, self.reconciliation = [], None, None
        self.skip = False
        self.tick_calls = 0
        self.closed = False
        self.runtime = None

    def observe(self):
        return self.observation

    def truth(self, *, at=None):
        return connection_truth(self.config, self.observation, at or self.clock())

    def capabilities(self, *, at=None):
        return capabilities(self.config, self.truth(at=at), Support(False, False, False, False), False, False)

    def snapshot(self):
        return AdapterSnapshot(self.observe(), self.generation, self.quarantine, self.reconciliation)

    def refresh(self, surface, *, context):
        if self.runtime:
            assert not self.runtime.api.lock._is_owned(), "I/O under snapshot lock"
        self.calls.append((surface, self.clock().mono))
        if self.skip:
            return DispatchResult("not-sent", error="deadline-exceeded")
        if surface == "health":
            self.observation = replace(self.observation, direct_health=self.clock().mono)
        return DispatchResult("accepted")

    def reconcile(self, *, epoch, context):
        assert not self.runtime.api.lock._is_owned(), "reconcile under snapshot lock"
        self.calls.append(("reconcile", self.clock().mono, epoch))
        # A7 is NOT proof. Deliberately nonqualifying by qualifies(); clearing
        # is adapter-owned and the scheduler must trust the returned snapshot.
        self.reconciliation = ReconciliationSnapshot(epoch, self.clock(), 1, {},
            False, True, True, True, cleared_by_relaxation=True)
        self.quarantine = None
        self.observation = replace(self.observation, ambiguous=False)
        return DispatchResult("accepted")

    def close(self):
        self.closed = True


class HueJobsTests(unittest.TestCase):
    def test_event_pump_errors_use_fixed_fields_and_one_minute_budget(self):
        connection = Mock()
        bridge = SimpleNamespace(_transport=SimpleNamespace(_connection=connection),
            pump_events=Mock(side_effect=RuntimeError("synthetic-private-diagnostic")))
        jobs = v3.HueJobs(bridge)
        with patch.object(jobs.stop, "is_set", side_effect=[False] * 4 + [True]), \
                patch.object(jobs.stop, "wait") as wait, \
                patch.object(v3.time, "monotonic", side_effect=[0, 1, 59.999, 60]), \
                self.assertLogs(v3.LOGGER, level="WARNING") as logs:
            jobs._run()
        self.assertEqual([r.getMessage() for r in logs.records], [
            "v3-scheduler-error light=- surface=events error=internal"] * 2)
        self.assertEqual(bridge.pump_events.call_args_list, [call(limit=1)] * 4)
        self.assertEqual(wait.call_args_list, [call(.1)] * 4)
        connection.assert_not_called()


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.files, self.clock = Files(), Clock()
        self.addCleanup(self.files.close)
        self.adapters = []
        def build(factory, row):
            adapter = ObservedAdapter(row.public.adapter, self.clock)
            self.adapters.append(adapter)
            return adapter
        with patch.object(v3.AdapterFactory, "wled", build):
            self.runtime = v3.Runtime(self.files.config(), producer=farbspiel, clock=self.clock)
        self.addCleanup(self.runtime.close)
        self.adapter = self.adapters[0]
        self.adapter.runtime = self.runtime

    def test_durable_library_and_house_share_the_serving_controller_lock(self):
        self.assertIsInstance(self.runtime.library, v3.library_v3.Library)
        self.assertIs(self.runtime.api.library, self.runtime.library)
        self.assertIs(self.runtime.library.lock, self.runtime.api.lock)
        self.assertIs(self.runtime.api.house.lock, self.runtime.api.lock)

    def test_health_current_static_cadence_and_no_catchup_burst(self):
        scheduler = self.runtime.scheduler
        for second in range(311):
            self.clock.now = second
            # One worker iteration per second, as a deterministic fake clock.
            scheduler.work("strip")
        for surface, maximum in (("health", 10), ("current", 10), ("layout", 300), ("effect-list", 300)):
            times = [c[1] for c in self.adapter.calls if c[0] == surface]
            self.assertGreaterEqual(len(times), 2)
            self.assertTrue(all(b - a == maximum for a, b in zip(times, times[1:])), (surface, times))
        before = len(self.adapter.calls)
        self.clock.advance(10000)
        scheduler.work("strip")
        self.assertEqual(len(self.adapter.calls), before + 1)

    def test_skipped_observation_stays_due_without_fabricated_freshness(self):
        self.adapter.skip = True
        self.runtime.scheduler.work("strip")
        self.assertEqual(self.adapter.observe().direct_health, 0)
        self.assertNotIn(("strip", "health"), self.runtime.scheduler.due)
        self.adapter.skip = False
        self.clock.advance(1)
        self.runtime.scheduler.work("strip")
        self.assertEqual(self.adapter.observe().direct_health, 0)
        self.clock.advance(4)
        for _ in range(4):
            self.runtime.scheduler.work("strip")
        self.assertEqual(self.adapter.observe().direct_health, 5)

    def test_scheduler_refusal_reports_each_dispatch_error_word(self):
        scheduler = self.runtime.scheduler
        for error in sorted(ADAPTER_ERRORS):
            with self.subTest(error=error):
                scheduler.log_after.clear()
                scheduler.due.clear()
                scheduler.last_attempt.clear()
                scheduler.retry_after.clear()
                with patch.object(self.adapter, "refresh", return_value=DispatchResult("not-sent", error=error)), \
                        self.assertLogs(v3.LOGGER, level="WARNING") as logs:
                    scheduler.work("strip")
                self.assertEqual([r.getMessage() for r in logs.records], [
                    f"v3-scheduler-refused light=strip surface=health error={error}"])
        self.assertEqual(scheduler.errors, 0)

    def test_scheduler_revalidates_dispatch_error_without_injected_text(self):
        # A normal DispatchResult rejects these. Simulate a broken adapter
        # bypassing that boundary. Only words in the logger's closed service
        # vocabulary survive, including the two exception-only error words.
        for error, expected in (("needs-secret\nsynthetic-private-diagnostic", "other"),
                                ("other", "other"), ("stale", "stale"),
                                ("persistence-failed", "persistence-failed"),
                                (["needs-secret"], "other")):
            with self.subTest(error=error):
                result = DispatchResult("not-sent", error="needs-secret")
                object.__setattr__(result, "error", error)
                self.runtime.scheduler.log_after.clear()
                self.clock.advance(60)
                with patch.object(self.adapter, "refresh", return_value=result), \
                        patch.object(self.runtime.scheduler, "_surface", return_value="health"), \
                        self.assertLogs(v3.LOGGER, level="WARNING") as logs:
                    self.runtime.scheduler.work("strip")
                self.assertEqual([r.getMessage() for r in logs.records], [
                    f"v3-scheduler-refused light=strip surface=health error={expected}"])
        self.assertEqual(self.runtime.scheduler.errors, 0)

    def test_scheduler_note_budget_is_per_light_and_code_even_if_reason_changes(self):
        scheduler = self.runtime.scheduler
        with self.assertLogs(v3.LOGGER, level="WARNING") as logs:
            scheduler._note("strip", "v3-scheduler-refused", 0, surface="health", error="needs-secret")
            scheduler._note("strip", "v3-scheduler-refused", 1, surface="layout", error="unsupported")
            scheduler._note("strip", "v3-scheduler-refused", 59.999, surface="current", error="internal")
            scheduler._note("pendant", "v3-scheduler-refused", 1, surface="tick", error="mqtt-disconnected")
            scheduler._note("strip", "v3-scheduler-error", 1, surface="current", error="internal")
            scheduler._note("strip", "v3-scheduler-refused", 60, surface="health", error="unsupported")
        self.assertEqual([r.getMessage() for r in logs.records], [
            "v3-scheduler-refused light=strip surface=health error=needs-secret",
            "v3-scheduler-refused light=pendant surface=tick error=mqtt-disconnected",
            "v3-scheduler-error light=strip surface=current error=internal",
            "v3-scheduler-refused light=strip surface=health error=unsupported"])
        self.assertEqual(len(scheduler.log_after), 3)

    def test_scheduler_error_reports_only_validated_adapter_word(self):
        for error in sorted(ERROR_STATUS):
            with self.subTest(error=error):
                self.runtime.scheduler.log_after.clear()
                with patch.object(self.adapter, "refresh", side_effect=AdapterError(error)), \
                        patch.object(self.runtime.scheduler, "_surface", return_value="health"), \
                        self.assertLogs(v3.LOGGER, level="WARNING") as logs:
                    self.runtime.scheduler.work("strip")
                self.assertEqual([r.getMessage() for r in logs.records], [
                    f"v3-scheduler-error light=strip surface=health error={error}"])
        self.assertEqual(self.runtime.scheduler.errors, len(ERROR_STATUS))

    def test_scheduler_adapter_error_without_word_does_not_escape_work(self):
        error = AdapterError.__new__(AdapterError)
        with patch.object(self.adapter, "refresh", side_effect=error), \
                self.assertLogs(v3.LOGGER, level="WARNING") as logs:
            self.runtime.scheduler.work("strip")
        self.assertEqual([r.getMessage() for r in logs.records], [
            "v3-scheduler-error light=strip surface=health error=other"])
        self.assertEqual(self.runtime.scheduler.errors, 1)
        self.assertEqual(self.runtime.scheduler.due[("strip", "health")], 5)
        self.runtime.scheduler.work("strip")
        self.assertEqual(self.runtime.scheduler.errors, 1)
        self.assertIn(("current", 0), self.adapter.calls)

    def test_scheduler_adapter_error_with_broken_word_does_not_escape_work(self):
        class BrokenWord(AdapterError):
            @property
            def word(self):
                raise RuntimeError("synthetic-private-diagnostic")

        error = BrokenWord.__new__(BrokenWord)
        with patch.object(self.adapter, "refresh", side_effect=error), \
                self.assertLogs(v3.LOGGER, level="WARNING") as logs:
            self.runtime.scheduler.work("strip")
        self.assertEqual([r.getMessage() for r in logs.records], ["v3-scheduler-error"])
        self.assertEqual(self.runtime.scheduler.errors, 1)
        self.assertEqual(self.runtime.scheduler.due[("strip", "health")], 5)
        self.runtime.scheduler.work("strip")
        self.assertEqual(self.runtime.scheduler.errors, 1)
        self.assertIn(("current", 0), self.adapter.calls)

    def test_scheduler_note_internal_failure_falls_back_once_per_window(self):
        with patch.object(v3, "_public_light_id", side_effect=RuntimeError("synthetic-private-diagnostic")), \
                self.assertLogs(v3.LOGGER, level="WARNING") as logs:
            for now in (0, 1, 59.999, 60):
                self.runtime.scheduler._note("strip", "v3-scheduler-refused", now,
                    surface="health", error="needs-secret")
        self.assertEqual([r.getMessage() for r in logs.records], ["v3-scheduler-refused"] * 2)

    def test_scheduler_note_logger_failure_never_escapes_or_retries_in_window(self):
        for failure in ([RuntimeError("synthetic-private-diagnostic"), None],
                        RuntimeError("synthetic-private-diagnostic")):
            with self.subTest(failure=type(failure).__name__):
                self.runtime.scheduler.log_after.clear()
                with patch.object(v3.LOGGER, "warning", side_effect=failure) as warning:
                    for now in (0, 1, 59.999):
                        self.runtime.scheduler._note("strip", "v3-scheduler-refused", now,
                            surface="health", error="needs-secret")
                self.assertEqual(warning.call_args_list, [
                    call("v3-scheduler-refused light=strip surface=health error=needs-secret"),
                    call("v3-scheduler-refused")])

    def test_scheduler_selection_exception_has_safe_context(self):
        with patch.object(self.adapter, "snapshot", side_effect=RuntimeError("synthetic-private-diagnostic")), \
                self.assertLogs(v3.LOGGER, level="WARNING") as logs:
            self.runtime.scheduler.work("strip")
        self.assertEqual([r.getMessage() for r in logs.records], [
            "v3-scheduler-error light=strip surface=other error=internal"])
        self.assertEqual(self.runtime.scheduler.errors, 1)

    def test_scheduler_note_revalidates_public_id_and_fixed_surface(self):
        with self.assertLogs(v3.LOGGER, level="WARNING") as logs:
            self.runtime.scheduler._note("strip\nsynthetic-private-diagnostic", "v3-scheduler-refused", 0,
                surface="health\nsynthetic-private-diagnostic", error="needs-secret")
        self.assertEqual([r.getMessage() for r in logs.records], [
            "v3-scheduler-refused light=- surface=other error=needs-secret"])

    def test_reconcile_stopped_offline_epoch_and_relaxation_without_qualifies(self):
        self.adapter.quarantine = QuarantineState(7, "direct", ("output:0",), (1,), "opaque")
        self.adapter.observation = replace(self.adapter.observe(), ambiguous=True, direct_health=None)
        self.assertFalse(self.runtime.api.playbacks["strip"]["running"])
        with patch.object(ReconciliationSnapshot, "qualifies", side_effect=AssertionError("proof-only check")):
            self.runtime.scheduler.work("strip")
        self.assertIn(("reconcile", 0, 7), self.adapter.calls)
        self.assertIsNone(self.adapter.snapshot().quarantine)
        self.assertTrue(self.adapter.snapshot().reconciliation.cleared_by_relaxation)
        self.assertFalse(self.runtime.api.playbacks["strip"]["running"])

    def test_foreign_end_preserves_house_reason_and_never_sends_a_look(self):
        with self.runtime.api.lock:
            playback = self.runtime.api.playbacks["strip"]
            playback.update(running=True, playing="scene", started_at=self.clock().wall)
        self.runtime.foreign("strip")
        self.runtime.process_events()
        self.assertFalse(playback["running"])
        self.assertEqual(playback["last_end"], dict(at=self.clock().wall, reason="foreign", look="none"))
        self.assertEqual(self.adapter.calls, [])
        # A stale callback cannot end a newer intent.
        self.runtime.events.put(("strip", self.runtime.api.generations["strip"] - 1))
        playback["running"] = True
        self.runtime.process_events()
        self.assertTrue(playback["running"])

    def test_shutdown_cancels_stops_threads_closes_and_flushes_journals(self):
        self.runtime.start()
        self.runtime.close()
        self.assertTrue(self.runtime.closed)
        self.assertTrue(self.adapter.closed)
        self.assertFalse(self.runtime.scheduler.thread.is_alive())
        self.assertTrue(self.runtime.scheduler.stop_event.is_set())
        self.runtime.close()
        self.assertEqual(self.runtime.handle({}), (503, {"error": "deadline-exceeded"}))

    def test_library_hook_and_maximum_16_light_status(self):
        seen = []
        def library_factory(state_dir):
            seen.append(state_dir)
            return v3.api_v3.MemoryLibrary(v3.factory_catalogue(farbspiel, self.clock().wall))
        self.runtime.close()
        runtime = v3.Runtime(self.files.config(), producer=farbspiel, clock=self.clock,
                             library_factory=library_factory)
        self.addCleanup(runtime.close)
        self.assertEqual(seen, [self.files.state])
        self.assertFalse(runtime.library_durable)
        maximum = runtime.api.status_size_reservation(lights=16)
        self.assertLessEqual(maximum, 131072)
        self.assertGreater(maximum, 100000)


class InertTests(unittest.TestCase):
    def test_listed_only_never_constructs_or_refreshes_a_drivable_adapter(self):
        files = Files()
        self.addCleanup(files.close)
        files.value["lights"][1]["listed_only"] = True
        with patch.object(v3.AdapterFactory, "wled", side_effect=AssertionError("listed constructor")):
            runtime = v3.Runtime(files.config(), producer=farbspiel)
        self.addCleanup(runtime.close)
        self.assertEqual(runtime.scheduler.ids, ())
        self.assertFalse((files.state / "lights").exists())
        adapter = runtime.registry.get("strip").adapter
        before = adapter.snapshot()
        for method, args, kwargs in (("set_power", (True,), {}), ("cancel", (), {}),
                                    ("pairing_start", (), {}), ("configure_connection", (), {"mode": "direct", "fallback": False})):
            result = getattr(adapter, method)(*args, **kwargs)
            self.assertEqual(result.error, "listed-only")
        self.assertEqual(adapter.snapshot(), before)
        entry = runtime.api.status()["lights"][1]
        self.assertEqual((entry["state"], entry["connection"]["active"], entry["house_enabled"]), ("listed-only", None, False))
        self.assertFalse(any(entry["capabilities"][k] for k in ("on_off", "colour", "effects", "spatial")))

    def test_deliberately_absent_modules_are_visible_unsupported_without_io(self):
        files = Files()
        self.addCleanup(files.close)
        files.value["lights"] = [light(listed=True), light("area", "hue", index=2), light("sky", "lametric-sky", index=3)]
        with patch.dict(v3.OPTIONAL_ADAPTERS, {"hue": "deliberately_absent_runtime_adapter",
                                             "lametric-sky": "deliberately_absent_runtime_adapter"}):
            runtime = v3.Runtime(files.config(), producer=farbspiel)
        self.addCleanup(runtime.close)
        self.assertEqual([entry["state"] for entry in runtime.api.status()["lights"]], ["listed-only", "unsupported", "unsupported"])
        self.assertFalse((files.state / "lights").exists())


if __name__ == "__main__":
    unittest.main()
