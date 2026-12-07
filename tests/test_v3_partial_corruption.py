"""Per-light rollback/corruption containment with a live fake-MQTT pendant."""

from dataclasses import asdict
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
        runtime.close()
        self.assertEqual(path.read_bytes(), before)

    def test_future_sky_binding_is_local_with_live_pendant(self):
        directory = self.seed("lametric-sky")
        path = directory / "sky-binding.json"
        self.check_content(path, dict(json.loads(path.read_bytes()), version=999))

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
