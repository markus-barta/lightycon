"""Per-light rollback/corruption containment with a live fake-MQTT pendant."""

from copy import deepcopy
from dataclasses import asdict, replace
import fcntl
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from service import farbspiel, v3_runtime as v3
from service.adapters import hue, pendant, wled
from service.adapters.base import DispatchContext
from fakes.hue_bridge_fake import HueBridgeFake, HueTLSFake
from fakes.wled_fake import WledFake
from test_adapter_pendant import Fixture
from test_v3_runtime import Clock, Files, light
from test_v3_runtime_http import memory_request


class PartialCorruption(unittest.TestCase):
    def setUp(self):
        self.files, self.clock = Files(), Clock()
        self.addCleanup(self.files.close)
        self.mqtt_fixture = Fixture(self, clock=self.clock, recovery_profile=False)
        self.recovery = self.files.root / "pendant-recovery.json"
        self.write(self.recovery, {})
        primary = light()
        primary["devices"][0] = dict(mac="02:00:00:00:10:01")
        primary.update(credential_file=str(self.mqtt_fixture.authority), options=dict(
            pendant_topics=list(self.mqtt_fixture.binding.topics),
            pendant_recovery_file=str(self.recovery)))
        self.files.value["lights"] = [primary, light("other", "wled", index=4)]
        self.fakes = {}
        self.enterContext(patch("socket.socket", side_effect=AssertionError("fakes only")))
        case = self
        def fake_wled(factory, row):
            journal = factory.journal(row)
            fake = WledFake(clock=case.clock, light=row.public.adapter.light)
            case.fakes[row.public.adapter.light] = fake
            return wled.WledAdapter(row.public.adapter,
                transport=fake.transport(binding_id=row.public.adapter.light), journal=journal)
        self.enterContext(patch.object(v3.AdapterFactory, "wled", fake_wled))

    def write(self, path, value):
        path.write_bytes(value if isinstance(value, bytes) else json.dumps(value).encode())
        path.chmod(0o600)

    def runtime(self):
        runtime = v3.from_environment(producer=farbspiel, environ=self.files.environ, clock=self.clock)
        self.addCleanup(runtime.close)
        return runtime

    def seed(self, kind):
        row = light("vr-sky" if kind == "lametric-sky" else "affected",
                    "wled" if kind == "ha" else kind, route="ha" if kind == "ha" else "direct", index=2)
        if kind == "ha":
            authority = self.files.root / "ha-authority"
            authority.write_bytes(b"synthetic-private-authority")
            authority.chmod(0o600)
            row.update(credential_file=str(authority), ha=dict(entities=["light.reference"], reviewed=True,
                profile="wled", user="reference_user"))
        if kind == "hue":
            directory = self.files.root / "hue-recovery"
            directory.mkdir(mode=0o700)
            row["devices"] = [dict(mac=HueTLSFake.bridge_mac)]
            row["options"] = dict(bridge_id=HueTLSFake.bridge_id, bridge_mac=HueTLSFake.bridge_mac,
                recovery_directory=str(directory), binding=json.loads(json.dumps(asdict(HueBridgeFake().binding))))
        if kind == "lametric-sky":
            key = self.files.root / "sky-key"
            key.write_bytes(b"synthetic-private-key")
            key.chmod(0o600)
            row["credential_file"] = str(key)
        self.files.value["lights"].append(row)
        self.files.write()
        runtime = self.runtime()
        affected = runtime.registry.get(row["id"]).adapter
        if kind == "nanoleaf":
            affected._persist()
        if kind == "hue":
            affected._load_recovery()
            affected._save_recovery()
            self.hue_journal = self.files.root / "hue-recovery" / (affected._recovery_key + ".json")
        runtime.close()
        self.lid = row["id"]
        self.directory = self.files.state / "lights" / self.lid
        return self.directory

    def assert_other_lights_work(self, runtime):
        adapter = runtime.registry.get("pendant").adapter
        self.assertIs(type(adapter), pendant.PendantAdapter)
        mqtt = self.mqtt_fixture.mqtt
        class Marker:
            @property
            def value(inner):
                return json.loads(self.recovery.read_bytes())
        mqtt.store = Marker()
        adapter._mqtt_module = mqtt
        runtime.scheduler.work("pendant")
        self.assertEqual(adapter.truth().state, "ready")
        raw = memory_request(farbspiel, SimpleNamespace(v3_runtime=runtime), "POST", "/api/start",
                             dict(contract_version=3), operation=1)
        self.assertEqual(int(raw.split()[1]), 200, raw)
        client = mqtt.clients[-1]
        for _ in range(3):
            due = runtime.next_frame.get("pendant", self.clock().mono)
            self.clock.advance(max(0, due - self.clock().mono))
            settings = asdict(runtime.api.play_settings("pendant"))
            phase = runtime.api.phase("pendant", self.clock())
            expected = farbspiel.step_payloads(settings, phase,
                {settings["program"]: runtime.api.recipe("pendant", settings["program"])})
            before = len(client.calls)
            runtime.paint("pendant")
            self.assertEqual(client.calls[before:], [(topic + "/set", expected[lamp], dict(qos=0, retain=False))
                for lamp, topic in zip(("up", "down"), adapter._binding.topics)])
            self.assertTrue(runtime.api.status()["running"])
        other = runtime.registry.get("other").adapter
        result = other.refresh("health", context=DispatchContext(self.clock().mono + 3, lambda: True))
        self.assertIsNone(result.error)
        self.assertEqual(other.truth().state, "ready")
        self.assertEqual(runtime.scheduler.errors, 0)

    def check_content(self, path, raw, *, quarantined=False, reason="content-unreadable"):
        self.write(path, raw)
        before = path.read_bytes()
        with self.assertLogs(level="WARNING") as logs:
            runtime = self.runtime()
            # Hue/pendant load their owning journals on first scheduled use.
            affected = runtime.registry.get(self.lid).adapter
            if isinstance(affected, hue.HueAdapter):
                affected._load_recovery()
        messages = [r.getMessage() for r in logs.records]
        self.assertEqual(messages, [f"v3-private-state-refused light={self.lid} reason={reason}"])
        if quarantined:
            self.assertIsNotNone(affected.snapshot().quarantine)
        else:
            self.assertIs(type(affected), v3.InertAdapter)
            self.assertEqual(affected.truth().state, "unsupported")
            self.assertEqual(affected.truth().connection["blocked"], "unsupported")
        self.assert_other_lights_work(runtime)
        # Exercise maintenance and shutdown too: neither may repair these bytes.
        if quarantined and hasattr(affected, "_persist"):
            with self.assertRaises(Exception):
                affected._persist()
        if isinstance(affected, hue.HueAdapter):
            with self.assertRaises(Exception):
                affected._save_recovery()
        if quarantined and callable(getattr(getattr(affected, "_state", None), "rebuild", None)):
            with self.assertRaises(v3.AdapterError):
                affected._state.rebuild()
        runtime.close()
        self.assertEqual(path.read_bytes(), before)

    def test_future_sky_binding_is_local_with_live_pendant(self):
        directory = self.seed("lametric-sky")
        path = directory / "sky-binding.json"
        self.check_content(path, dict(json.loads(path.read_bytes()), version=999))

    def check_unknown_fields(self, kind, relative, *, quarantined=False, nested=()):
        directory = self.seed(kind)
        path = self.hue_journal if relative is None else directory / relative
        if not path.exists():
            from service.adapters.lametric_sky import PrivatePin, PrivateState
            store = PrivatePin(directory) if relative == "sky-pin.json" else PrivateState(directory)
            self.write(path, store.data)
        known = json.loads(path.read_bytes())
        if known is None and kind == "wled":
            runtime = self.runtime()
            runtime.registry.get(self.lid).adapter._save_recovery()
            runtime.close()
            known = json.loads(path.read_bytes())
        if kind == "hue" and relative is None:
            work = dict(kind="light", fields=dict(on=dict(on=False)),
                        element=HueBridgeFake().binding.elements[0].light, closed=True)
            state = dict(element=0, on=True, brightness=80, xy=dict(x=.3, y=.3))
            known.update(epoch=1, serial=1, pending={"1": work},
                monitors=[dict(work=deepcopy(work), dispatch=1, current=state, baseline=deepcopy(state))],
                diagnostic=dict(epoch=1, result="cleared by relaxation"))
        for location in ((), *nested):
            with self.subTest(location=location):
                value = deepcopy(known)
                record = value
                for key in location:
                    record = record[key]
                record["future_field"] = {"opaque": [1, "retain-verbatim"]}
                self.check_content(path, value, quarantined=quarantined,
                    reason="recovery-unreadable" if quarantined or kind == "wled" and relative != "binding.json"
                    else "content-unreadable")

    def test_unknown_nanoleaf_fields_preserve_bytes_and_contain_only_that_light(self):
        self.check_unknown_fields("nanoleaf", "routes/direct/recovery.json", quarantined=True)

    def test_unknown_wled_fields_preserve_bytes_and_contain_only_that_light(self):
        self.check_unknown_fields("wled", "routes/direct/recovery.json", nested=(("backoff",),))

    def test_unknown_ha_fields_preserve_bytes_and_contain_only_that_light(self):
        self.check_unknown_fields("ha", "routes/ha/recovery.json", quarantined=True, nested=(("backoff",),))

    def test_unknown_hue_fields_preserve_bytes_and_contain_only_that_light(self):
        self.check_unknown_fields("hue", None, quarantined=True, nested=(
            ("backoff",), ("pending", "1"), ("pending", "1", "fields", "on"),
            ("monitors", 0), ("monitors", 0, "work"), ("monitors", 0, "current"),
            ("monitors", 0, "baseline"), ("monitors", 0, "baseline", "xy"), ("diagnostic",)))

    def test_unknown_runtime_manifest_fields_preserve_bytes_and_contain_only_that_light(self):
        self.check_unknown_fields("wled", "binding.json")

    def test_unknown_hue_nonlight_work_fields_preserve_bytes(self):
        self.seed("hue")
        known = json.loads(self.hue_journal.read_bytes())
        for kind in ("claim", "release", "stream"):
            with self.subTest(kind=kind):
                value = dict(known, epoch=1, serial=1, pending={"1": dict(kind=kind,
                    element=None, fields=dict(future_field=True))})
                self.check_content(self.hue_journal, value, quarantined=True, reason="recovery-unreadable")

    def test_unknown_pendant_binding_fields_preserve_bytes_and_contain_only_that_light(self):
        self.seed("wled")
        self.lid = "pendant"
        path = self.files.state / "lights/pendant/binding.json"
        self.write(path, dict(json.loads(path.read_bytes()), future_field=True))
        before = path.read_bytes()
        with self.assertLogs(v3.LOGGER, level="WARNING"):
            runtime = self.runtime()
        self.assertIs(type(runtime.registry.get("pendant").adapter), v3.InertAdapter)
        for lid in ("other", "affected"):
            other = runtime.registry.get(lid).adapter
            self.assertIsNone(other.refresh("health", context=DispatchContext(self.clock().mono + 3, lambda: True)).error)
            self.assertEqual(other.truth().state, "ready")
        runtime.close()
        self.assertEqual(path.read_bytes(), before)

    def test_unknown_sky_binding_fields_preserve_bytes_and_contain_only_that_light(self):
        self.check_unknown_fields("lametric-sky", "sky-binding.json")

    def test_unknown_sky_pin_fields_preserve_bytes_and_contain_only_that_light(self):
        self.check_unknown_fields("lametric-sky", "sky-pin.json")

    def test_unknown_sky_state_fields_preserve_bytes_and_contain_only_that_light(self):
        self.check_unknown_fields("lametric-sky", "sky-state.json", quarantined=True, nested=(("recovery",),))

    def test_unknown_pendant_journal_fields_preserve_bytes_and_contain_only_that_light(self):
        self.seed("wled")
        runtime = self.runtime()
        self.assert_other_lights_work(runtime)
        runtime.close()
        value = json.loads(self.recovery.read_bytes())
        value["future_field"] = {"opaque": True}
        self.write(self.recovery, value)
        before = self.recovery.read_bytes()
        runtime = self.runtime()
        affected = runtime.registry.get("pendant").adapter
        affected._mqtt_module = self.mqtt_fixture.mqtt
        with self.assertLogs("service.adapters.pendant", level="WARNING"):
            runtime.scheduler.work("pendant")
        self.assertIsNotNone(affected.snapshot().quarantine)
        self.assertFalse(affected._save())
        for lid in ("other", "affected"):
            other = runtime.registry.get(lid).adapter
            self.assertIsNone(other.refresh("health", context=DispatchContext(self.clock().mono + 3, lambda: True)).error)
            self.assertEqual(other.truth().state, "ready")
        runtime.close()
        self.assertEqual(self.recovery.read_bytes(), before)

    def test_future_hue_manifest_is_local_with_live_pendant(self):
        directory = self.seed("hue")
        path = directory / "binding.json"
        self.check_content(path, dict(json.loads(path.read_bytes()), version=999))

    def test_future_nanoleaf_journal_keeps_quarantine_with_live_pendant(self):
        directory = self.seed("nanoleaf")
        path = directory / "routes/direct/recovery.json"
        self.check_content(path, dict(json.loads(path.read_bytes()), version=999),
                           quarantined=True, reason="recovery-unreadable")

    def test_malformed_sky_binding_is_local(self):
        self.check_content(self.seed("lametric-sky") / "sky-binding.json", b'{"private-input":')

    def test_malformed_manifest_is_local(self):
        self.check_content(self.seed("hue") / "binding.json", b'{"private-input":')

    def test_malformed_nanoleaf_journal_keeps_quarantine(self):
        self.check_content(self.seed("nanoleaf") / "routes/direct/recovery.json", b'{"private-input":',
                           quarantined=True, reason="recovery-unreadable")

    def test_mismatched_manifest_stays_inert(self):
        path = self.seed("hue") / "binding.json"
        self.check_content(path, dict(json.loads(path.read_bytes()), binding="different"), reason="binding-mismatch")

    def test_mismatched_nanoleaf_journal_keeps_quarantine(self):
        path = self.seed("nanoleaf") / "routes/direct/recovery.json"
        self.check_content(path, dict(json.loads(path.read_bytes()), binding="different"),
                           quarantined=True, reason="recovery-unreadable")

    def test_unregistered_journal_is_local_without_adopting_it_on_retry(self):
        directory = self.seed("nanoleaf")
        manifest = directory / "binding.json"
        self.write(manifest, dict(json.loads(manifest.read_bytes()), journals=[]))
        before = manifest.read_bytes()
        path = directory / "routes/direct/recovery.json"
        self.check_content(path, dict(version=999))
        self.assertEqual(manifest.read_bytes(), before)

    def test_future_wled_journal_is_local(self):
        path = self.seed("wled") / "routes/direct/recovery.json"
        self.check_content(path, dict(version=999), reason="recovery-unreadable")

    def test_deep_wled_journal_is_local_before_deepcopy(self):
        path = self.seed("wled") / "routes/direct/recovery.json"
        self.check_content(path, b"[" * 100000 + b"]" * 100000, reason="recovery-unreadable")

    def test_deep_nanoleaf_journal_is_local(self):
        self.check_content(self.seed("nanoleaf") / "routes/direct/recovery.json",
                           b"[" * 65 + b"]" * 65, quarantined=True, reason="recovery-unreadable")

    def test_deep_ha_journal_is_local(self):
        self.check_content(self.seed("ha") / "routes/ha/recovery.json",
                           b"[" * 65 + b"]" * 65, quarantined=True, reason="recovery-unreadable")

    def test_deep_hue_journal_is_local(self):
        self.seed("hue")
        self.check_content(self.hue_journal, b"[" * 65 + b"]" * 65,
                           quarantined=True, reason="recovery-unreadable")

    def test_deep_sky_binding_is_local(self):
        self.check_content(self.seed("lametric-sky") / "sky-binding.json", b"[" * 65 + b"]" * 65)

    def test_deep_sky_pin_is_local(self):
        self.check_content(self.seed("lametric-sky") / "sky-pin.json", b"[" * 65 + b"]" * 65)

    def test_deep_sky_state_stays_quarantined(self):
        path = self.seed("lametric-sky") / "sky-state.json"
        self.write(path, b"[" * 65 + b"]" * 65)
        before = path.read_bytes()
        with self.assertLogs(v3.LOGGER, level="WARNING"):
            runtime = self.runtime()
        adapter = runtime.registry.get(self.lid).adapter
        self.assertIsNotNone(adapter.snapshot().quarantine)
        self.assert_other_lights_work(runtime)
        runtime.close()
        self.assertEqual(path.read_bytes(), before)

    def test_deep_pendant_journal_stays_quarantined(self):
        self.seed("wled")
        self.write(self.recovery, b"[" * 65 + b"]" * 65)
        before = self.recovery.read_bytes()
        runtime = self.runtime()
        adapter = runtime.registry.get("pendant").adapter
        adapter._mqtt_module = self.mqtt_fixture.mqtt
        with self.assertLogs("service.adapters.pendant", level="WARNING"):
            runtime.scheduler.work("pendant")
        self.assertIsNotNone(adapter.snapshot().quarantine)
        self.assertTrue(all(not c.calls for c in self.mqtt_fixture.mqtt.clients))
        runtime.close()
        self.assertEqual(self.recovery.read_bytes(), before)

    def test_standalone_private_readers_reject_excessive_depth(self):
        from service import library, library_v3
        from service.adapters import ha_recovery, nanoleaf, wled_io
        path = self.files.root / "nested.json"
        self.write(path, b"[" * 65 + b"]" * 65)
        nano = nanoleaf.RecoveryJournal.__new__(nanoleaf.RecoveryJournal)
        nano.path = str(path)
        wled_store = wled_io.RecoveryJournal.__new__(wled_io.RecoveryJournal)
        wled_store.path = path
        readers = (ha_recovery.HARecoveryFile(path).load, nano.load, wled_store._read,
                   lambda: library_v3._decoded(path.read_bytes()))
        for read in readers:
            with self.subTest(reader=read):
                with self.assertRaises((ValueError, v3.AdapterError)):
                    read()
        settings = self.files.root / "settings.json"
        self.write(settings, path.read_bytes())
        with self.assertRaises(ValueError):
            library.SnapshotStore(self.files.root).read()

    def test_nanoleaf_authority_custody_stays_local(self):
        directory = self.seed("nanoleaf")
        authority = directory / "credentials" / "authority"
        self.write(authority, b"synthetic-private-authority")
        authority.chmod(0o644)
        runtime = self.runtime()
        adapter = runtime.registry.get(self.lid).adapter
        self.assertIsNot(type(adapter), v3.InertAdapter)
        with self.assertRaises(v3.AdapterError) as caught:
            adapter._load()
        self.assertEqual(caught.exception.word, "not-paired")
        self.assert_other_lights_work(runtime)

    def test_sky_pin_custody_stays_needs_secret(self):
        path = self.seed("lametric-sky") / "sky-pin.json"
        self.write(path, dict(version=1, pin=None, reset_consumed=False))
        before = path.read_bytes()
        path.chmod(0o644)
        runtime = self.runtime()
        adapter = runtime.registry.get(self.lid).adapter
        self.assertIsNot(type(adapter), v3.InertAdapter)
        self.assertEqual(adapter.truth().state, "needs-secret")
        self.assert_other_lights_work(runtime)
        runtime.close()
        self.assertEqual(path.read_bytes(), before)

    def test_private_depth_limit_counts_containers_outside_strings(self):
        path = self.files.root / "nested.json"
        self.write(path, b"[" * 64 + b'"[\\\"{]"' + b"]" * 64)
        value = v3._private_json(path)
        for _ in range(64):
            value = value[0]
        self.assertEqual(value, '["{]')
        self.write(path, b"[" * 65 + b"]" * 65)
        with self.assertRaises(v3.PrivateStateError):
            v3._private_json(path)
        # Match json.loads' encoding detection; UTF-16 must not bypass the scan.
        self.write(path, ('["\\\"",' + '[' * 65 + ']' * 65 + ']').encode("utf-16"))
        with self.assertRaises(v3.PrivateStateError):
            v3._private_json(path)

    def _stray_siblings(self, kind):
        directory = self.seed(kind)
        if kind == "hue":
            directory = self.hue_journal.parent
        backup = directory / "recovery.json.bak"
        self.write(backup, b"unrelated backup")
        backup.chmod(0o644)
        (directory / "latest").symlink_to(self.files.root)
        runtime = self.runtime()
        self.assertIsNot(type(runtime.registry.get(self.lid).adapter), v3.InertAdapter)
        self.assert_other_lights_work(runtime)

    def test_wled_ignores_unrelated_siblings(self):
        self._stray_siblings("wled")

    def test_hue_ignores_unrelated_recovery_siblings(self):
        self._stray_siblings("hue")

    def test_nanoleaf_ignores_unrelated_siblings(self):
        self._stray_siblings("nanoleaf")

    def test_selected_route_ignores_unopened_json_sibling(self):
        directory = self.seed("wled")
        unused = directory / "routes/direct/unused.json"
        self.write(unused, {})
        unused.chmod(0o644)
        runtime = self.runtime()
        self.assertIsNot(type(runtime.registry.get(self.lid).adapter), v3.InertAdapter)

    def test_binding_mismatch_does_not_inspect_unused_journal_custody(self):
        directory = self.seed("wled")
        manifest = directory / "binding.json"
        self.write(manifest, dict(json.loads(manifest.read_bytes()), binding="different"))
        (directory / "routes/direct/recovery.json").chmod(0o644)
        with self.assertLogs(v3.LOGGER, level="WARNING") as logs:
            runtime = self.runtime()
        self.assertEqual([r.getMessage() for r in logs.records],
                         [f"v3-private-state-refused light={self.lid} reason=binding-mismatch"])
        self.assertIs(type(runtime.registry.get(self.lid).adapter), v3.InertAdapter)
        self.assert_other_lights_work(runtime)

    def test_hue_busy_is_blocked_without_freezing_valid_content(self):
        self.seed("hue")
        before = self.hue_journal.read_bytes()
        fd = os.open(self.hue_journal.with_suffix(".lock"), os.O_RDWR)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        runtime = self.runtime()
        adapter = runtime.registry.get(self.lid).adapter
        with self.assertLogs("service.adapters.hue", level="WARNING") as logs:
            adapter._load_recovery()
        self.assertEqual([r.getMessage() for r in logs.records],
                         [f"v3-private-state-refused light={self.lid} reason=recovery-busy"])
        self.assertIsNotNone(adapter.snapshot().quarantine)
        self.assertFalse(adapter.bridge._recovery.rejected(adapter._recovery_key))
        self.assertTrue(adapter._recovery_bad)
        self.assert_other_lights_work(runtime)
        runtime.close()
        self.assertEqual(runtime.shutdown_errors, 0)
        self.assertEqual(self.hue_journal.read_bytes(), before)

    def test_hue_shutdown_retries_a_transient_recovery_save_failure(self):
        self.seed("hue")
        runtime = self.runtime()
        adapter = runtime.registry.get(self.lid).adapter
        adapter._load_recovery()
        journal = adapter.bridge._recovery
        adapter._suspicion_k, adapter._last_suspicion_wall = 2, 1234.0
        with patch.object(journal, "save", side_effect=OSError(28, "transient")):
            with self.assertRaises(hue.AdapterError) as error:
                adapter._save_recovery()
        self.assertEqual(error.exception.word, "persistence-failed")
        self.assertTrue(adapter._recovery_bad)
        self.assertFalse(journal.rejected(adapter._recovery_key))
        self.assertIsNotNone(adapter.snapshot().quarantine)
        before = json.loads(self.hue_journal.read_bytes())
        self.assertEqual(before["backoff"]["k"], 0)
        self.assertFalse(before["quarantined"])

        runtime.close()
        self.assertEqual(runtime.shutdown_errors, 0)
        saved = json.loads(self.hue_journal.read_bytes())
        self.assertEqual(saved["backoff"], dict(k=2, last_suspicion=1234.0))
        self.assertTrue(saved["quarantined"])
        replacement = self.runtime().registry.get(self.lid).adapter
        replacement._load_recovery()
        self.assertEqual(replacement._suspicion_k, 2)
        self.assertIsNotNone(replacement.snapshot().quarantine)

    def test_hue_busy_key_cannot_save_after_the_other_owner_exits(self):
        self.seed("hue")
        record = json.loads(self.hue_journal.read_bytes())
        record.update(quarantined=True, epoch=3, backoff=dict(k=4, last_suspicion=1000.0))
        self.write(self.hue_journal, record)
        before = self.hue_journal.read_bytes()
        fd = os.open(self.hue_journal.with_suffix(".lock"), os.O_RDWR)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        runtime = self.runtime()
        adapter = runtime.registry.get(self.lid).adapter
        journal, key = adapter.bridge._recovery, adapter._recovery_key
        with self.assertLogs("service.adapters.hue", level="WARNING") as logs:
            adapter._load_recovery()
        self.assertEqual([r.getMessage() for r in logs.records],
                         [f"v3-private-state-refused light={self.lid} reason=recovery-busy"])
        fcntl.flock(fd, fcntl.LOCK_UN)

        with self.assertNoLogs("service.adapters.hue", level="WARNING"):
            with self.assertRaises((BlockingIOError, ValueError)):
                journal.save(key, dict(record, epoch=1, backoff=dict(k=0, last_suspicion=None)))
            with self.assertRaises(hue.AdapterError) as error:
                adapter._save_recovery()
        self.assertEqual(error.exception.word, "persistence-failed")
        self.assertFalse(journal.rejected(key))
        self.assertIsNotNone(adapter.snapshot().quarantine)
        self.assertEqual(self.hue_journal.read_bytes(), before)
        runtime.close()
        self.assertEqual(runtime.shutdown_errors, 0)
        self.assertEqual(self.hue_journal.read_bytes(), before)
        self.assertFalse(self.hue_journal.with_suffix(".pending").exists())

    def test_hue_fifo_swap_is_nonblocking_and_local(self):
        self.seed("hue")
        runtime = self.runtime()  # Swap after the runtime's custody preflight.
        self.hue_journal.unlink()
        os.mkfifo(self.hue_journal, 0o600)
        adapter = runtime.registry.get(self.lid).adapter
        real_open, flags_seen = os.open, []
        def nonblocking_open(path, flags, *args, **kwargs):
            if os.fspath(path) == self.hue_journal.name:
                flags_seen.append(flags)
                self.assertTrue(flags & os.O_NONBLOCK)
            return real_open(path, flags, *args, **kwargs)
        with patch("os.open", nonblocking_open), self.assertLogs(level="WARNING"):
            adapter._load_recovery()
        self.assertTrue(flags_seen)
        self.assertIsNotNone(adapter.snapshot().quarantine)
        self.assert_other_lights_work(runtime)

    def test_ha_migration_write_failure_does_not_freeze_valid_content(self):
        path = self.seed("ha") / "routes/ha/recovery.json"
        value = json.loads(path.read_bytes())
        value.update(schema=1, disabled=False)
        value.pop("backoff")
        value.pop("incidents")
        self.write(path, value)
        before = path.read_bytes()
        atomic, journals = v3._atomic, []
        original = v3.AdapterFactory.journal
        def track(factory, row, **kwargs):
            journal = original(factory, row, **kwargs)
            if row.public.adapter.light == self.lid:
                journals.append(journal)
            return journal
        def fail_migration(target, value, **kwargs):
            if target == path:
                raise OSError("synthetic write failure")
            return atomic(target, value, **kwargs)
        with patch.object(v3, "_atomic", fail_migration), patch.object(v3.AdapterFactory, "journal", track), \
                self.assertLogs(v3.LOGGER, level="WARNING") as logs:
            runtime = self.runtime()
        self.assertEqual([r.getMessage() for r in logs.records],
                         [f"v3-private-state-refused light={self.lid} reason=recovery-write-failed"])
        self.assertEqual(len(journals), 1)
        self.assertFalse(journals[0].rejected())
        self.assertIsNotNone(runtime.registry.get(self.lid).adapter.snapshot().quarantine)
        self.assert_other_lights_work(runtime)
        runtime.close()
        self.assertEqual(path.read_bytes(), before)

    def test_ha_fallback_binding_mismatch_uses_binding_reason(self):
        self.seed("wled")
        runtime = self.runtime()
        factory = v3.AdapterFactory(runtime)
        row = next(r for r in runtime.config.lights if r.public.adapter.light == self.lid)
        # A reviewed HA route need not contact its transport to refuse binding.
        row = replace(row, routes=(replace(row.routes[0], route="ha"),))
        with patch.object(factory, "check_other_routes", side_effect=v3.BindingMismatch), \
                self.assertLogs(v3.LOGGER, level="WARNING") as logs:
            adapter = factory.route_adapter(row, "ha")
        self.assertEqual([r.getMessage() for r in logs.records],
                         [f"v3-private-state-refused light={self.lid} reason=binding-mismatch"])
        self.assertIs(type(adapter), v3.InertAdapter)

    def test_pendant_binding_mismatch_is_not_ready_in_http_status(self):
        self.files.write()
        self.runtime().close()
        row = self.files.value["lights"][0]
        row["devices"][0] = dict(mac="02:00:00:00:10:99")
        self.files.write()
        with self.assertLogs(v3.LOGGER, level="WARNING"):
            runtime = self.runtime()
        raw = memory_request(farbspiel, SimpleNamespace(v3_runtime=runtime), "GET", "/api/status")
        self.assertEqual(int(raw.split()[1]), 200, raw)
        status = json.loads(raw.split(b"\r\n\r\n", 1)[1])
        affected = next(entry for entry in status["lights"] if entry["id"] == "pendant")
        self.assertEqual(affected["state"], "unsupported")
        self.assertFalse(affected["reachable"])
        self.assertEqual(affected["connection"]["blocked"], "unsupported")

    def test_future_hue_recovery_keeps_quarantine(self):
        self.seed("hue")
        self.check_content(self.hue_journal, dict(json.loads(self.hue_journal.read_bytes()), version=999),
                           quarantined=True, reason="recovery-unreadable")

    def test_future_ha_ledger_keeps_quarantine(self):
        path = self.seed("ha") / "routes/ha/recovery.json"
        self.check_content(path, dict(json.loads(path.read_bytes()), schema=999),
                           quarantined=True, reason="recovery-unreadable")

    def test_malformed_ha_ledger_keeps_quarantine(self):
        self.check_content(self.seed("ha") / "routes/ha/recovery.json", b'{"private-input":',
                           quarantined=True, reason="recovery-unreadable")

    def test_future_pendant_journal_keeps_quarantine_without_blocking_others(self):
        self.seed("wled")
        self.write(self.recovery, dict(version=999))
        before = self.recovery.read_bytes()
        runtime = self.runtime()
        adapter = runtime.registry.get("pendant").adapter
        adapter._mqtt_module = self.mqtt_fixture.mqtt
        with self.assertLogs("service.adapters.pendant", level="WARNING") as logs:
            runtime.scheduler.work("pendant")
        self.assertEqual([r.getMessage() for r in logs.records],
            ["v3-private-state-refused light=pendant reason=recovery-unreadable"])
        self.assertIsNotNone(adapter.snapshot().quarantine)
        self.assertTrue(self.mqtt_fixture.mqtt.clients)
        for client in self.mqtt_fixture.mqtt.clients:
            self.assertEqual(client.calls, [])  # health connects but publishes no output
        for lid in ("other", "affected"):
            other = runtime.registry.get(lid).adapter
            self.assertIsNone(other.refresh("health", context=DispatchContext(self.clock().mono + 3, lambda: True)).error)
            self.assertEqual(other.truth().state, "ready")
        runtime.close()
        self.assertEqual(self.recovery.read_bytes(), before)

    def test_future_sky_pin_is_local(self):
        self.check_content(self.seed("lametric-sky") / "sky-pin.json", dict(version=999))

    def test_future_sky_state_keeps_quarantine_and_cannot_rebuild(self):
        path = self.seed("lametric-sky") / "sky-state.json"
        self.write(path, dict(version=999))
        before = path.read_bytes()
        with self.assertLogs(v3.LOGGER, level="WARNING") as logs:
            runtime = self.runtime()
        self.assertEqual([r.getMessage() for r in logs.records],
            [f"v3-private-state-refused light={self.lid} reason=recovery-unreadable"])
        adapter = runtime.registry.get(self.lid).adapter
        self.assertIsNotNone(adapter.snapshot().quarantine)
        with self.assertRaises(v3.AdapterError):
            adapter._state.rebuild()
        self.assert_other_lights_work(runtime)
        runtime.close()
        self.assertEqual(path.read_bytes(), before)

    def test_custody_still_refuses_before_corrupt_content_is_parsed(self):
        directory = self.seed("lametric-sky")
        manifest = directory / "binding.json"
        self.write(manifest, b'{"private-input":')
        path = directory / "sky-binding.json"
        saved = path.read_bytes()
        for violation in ("mode", "symlink", "hardlink", "fifo", "owner"):
            with self.subTest(violation=violation):
                if violation == "mode":
                    path.chmod(0o644)
                elif violation == "symlink":
                    path.unlink()
                    path.symlink_to(manifest)
                elif violation == "hardlink":
                    path.unlink()
                    os.link(manifest, path)
                elif violation == "fifo":
                    path.unlink()
                    os.mkfifo(path, 0o600)
                original = type(path).lstat
                def wrong_owner(candidate, *args, **kwargs):
                    info = original(candidate, *args, **kwargs)
                    if candidate == path:
                        return os.stat_result(info[:4] + (info.st_uid + 1,) + info[5:])
                    return info
                manager = (patch.object(type(path), "lstat", wrong_owner)
                           if violation == "owner" else patch.dict({}, {}))
                with manager, self.assertRaises(v3.ConfigurationError) as caught:
                    self.runtime()
                self.assertEqual(caught.exception.light, self.lid)
                self.assertEqual(caught.exception.check,
                    dict(mode="mode", symlink="symlink", hardlink="links", fifo="type", owner="owner")[violation])
                path.unlink()
                self.write(path, saved)
                self.assertEqual(manifest.read_bytes(), b'{"private-input":')
