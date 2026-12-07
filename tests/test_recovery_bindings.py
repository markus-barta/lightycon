"""Physical recovery identities, legacy journals and restart safety; fakes only."""

from copy import deepcopy
from dataclasses import asdict, replace
import json
import os
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from service.adapters.base import AdapterConfig, revision
from service.adapters import hue, nanoleaf
from service.adapters.memory import ManualClock
from fakes.hue_bridge_fake import HueBridgeFake, HueTLSFake, resource_id
from fakes.nanoleaf_fake import NanoleafFake
from service import v3_runtime as v3
from test_v3_runtime import Clock, Files, light


class NanoleafBindings(unittest.TestCase):
    def setUp(self):
        self.clock = ManualClock()
        self.fake = NanoleafFake(self.clock)
        self.config = AdapterConfig("panels", "nanoleaf")
        self.panels = (11, 12)
        self.addCleanup(patch.stopall)
        patch("socket.socket", side_effect=AssertionError("fakes only")).start()

    def adapter(self, config=None, panels=None):
        return nanoleaf.NanoleafAdapter(config or self.config, transport=self.fake, clock=self.clock,
            wait=self.clock.advance, reviewed_panels=self.panels if panels is None else panels,
            recovery_store=self.fake.recovery_store, process_instance="test-process")

    def saved(self, *, legacy=False, pending=False):
        adapter = self.adapter()
        adapter._ordinal, adapter._epoch_number, adapter._close_through = 7, 3, 7
        adapter._suspicions, adapter._last_suspicion = 2, self.clock().wall
        adapter._recovery_events = [dict(code="nanoleaf-suspected-late-write", light="panels", k=2, epoch=3)]
        adapter._last_recovery = dict(epoch=2, method="cleared by relaxation", violation=None, observed=dict(on=True))
        adapter._persist()
        value = self.fake.recovery_store.load()
        if legacy:
            value["binding"] = revision([asdict(self.config), "direct", sorted(self.panels)])
        if pending:
            value.update(epoch=dict(number=3, through=7, kinds=["power"]),
                         work=[dict(ordinal=7, kind="power", target=dict(on=False))],
                         monitor=dict(targets=[dict(on=False)], intent=dict(on=True), baseline=dict(on=True)))
        self.fake.recovery_store.save(value)
        return value

    def assert_retained(self, adapter, value):
        self.assertEqual(adapter._work, {r["ordinal"]: r for r in value["work"]})
        self.assertEqual(adapter._last_recovery, value["clearance"])
        self.assertEqual(adapter._recovery_events, value["events"])
        self.assertEqual((adapter._ordinal, adapter._epoch_number, adapter._suspicions), (7, 3, 2))
        self.assertEqual(adapter._last_suspicion, value["last_suspicion"])
        self.assertEqual(adapter.quarantine_status() is not None, value["epoch"] is not None)
        adapter._persist()
        self.assertEqual(self.fake.recovery_store.load(), dict(value, binding=adapter._recovery_binding()))

    def test_nonphysical_flags_keep_idle_and_pending_safety_state(self):
        for pending in (False, True):
            for flag in ("house_enabled", "listed_only", "fallback"):
                with self.subTest(pending=pending, flag=flag):
                    self.fake.recovery_store.save(None)
                    value = self.saved(pending=pending)
                    adapter = self.adapter(replace(self.config, **{flag: True}))
                    self.assertEqual(adapter._recovery_binding(), value["binding"])
                    self.assert_retained(adapter, value)

    def test_legacy_current_config_loads_idle_and_pending_then_saves_new_binding(self):
        for pending in (False, True):
            with self.subTest(pending=pending):
                self.fake.recovery_store.save(None)
                value = self.saved(legacy=True, pending=pending)
                adapter = self.adapter()
                self.assertEqual(self.fake.recovery_store.load(), value)
                self.assertNotEqual(adapter._recovery_binding(), value["binding"])
                self.assert_retained(adapter, value)

    def test_physical_changes_refuse_both_formulas_without_rewriting(self):
        for legacy in (False, True):
            for change in ("panels", "light", "credential_owner"):
                with self.subTest(legacy=legacy, change=change):
                    self.fake.recovery_store.save(None)
                    value = self.saved(legacy=legacy, pending=True)
                    config = replace(self.config, **{change: "different"}) if change != "panels" else self.config
                    adapter = self.adapter(config, (11, 19) if change == "panels" else None)
                    self.assertIsNotNone(adapter.quarantine_status())
                    self.assertEqual(adapter._work, {})
                    self.assertIsNone(adapter._relax_after)
                    self.assertEqual(self.fake.recovery_store.load(), value)

    def test_legacy_formula_does_not_guess_prior_nonphysical_flags(self):
        value = self.saved(legacy=True, pending=True)
        adapter = self.adapter(replace(self.config, house_enabled=True))
        self.assertIsNotNone(adapter.quarantine_status())
        self.assertEqual(adapter._work, {})
        self.assertEqual(self.fake.recovery_store.load(), value)


class HueBindings(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        os.chmod(directory.name, 0o700)
        self.directory = directory.name
        self.journal = hue.HueRecoveryJournal(directory.name)
        self.model = HueBridgeFake()
        self.config = AdapterConfig("area", "hue")
        self.bridges = []
        self.addCleanup(self.close)

    def close(self):
        for bridge in self.bridges:
            bridge.close()

    def adapter(self, binding=None, config=None):
        model = HueBridgeFake()
        bridge = hue.HueBridge(model, clock=model.clock, wait=model.clock.advance, recovery=self.journal)
        self.bridges.append(bridge)
        adapter = hue.HueAdapter(config or self.config, bridge=bridge, binding=binding or self.model.binding)
        adapter._load_recovery()
        return adapter

    def saved(self, *, legacy=False, pending=False):
        directory = os.path.join(self.directory, str(len(self.bridges)))
        os.mkdir(directory, 0o700)
        self.journal = hue.HueRecoveryJournal(directory)
        adapter = self.adapter()
        adapter._quarantine_epoch, adapter._write_serial = 3, 7
        adapter._suspicion_k, adapter._last_suspicion_wall = 2, self.model.clock().wall
        adapter._recovery_record = dict(result="cleared by relaxation", epoch=2)
        adapter._monitors = [dict(dispatch=6, work=dict(kind="light", element=resource_id(200),
            fields=dict(on=dict(on=False)), closed=True), current=dict(on=True, brightness=80),
            baseline=dict(on=True, brightness=80), suspected=True)]
        if pending:
            adapter._pending_work = {"7": dict(kind="light", element=resource_id(200),
                fields=dict(on=dict(on=False)), closed=True)}
            adapter._restore_quarantine()
        adapter._save_recovery()
        value = self.journal.load(adapter._recovery_key, outputs=adapter._output_keys)
        if legacy:
            value["binding"] = revision(asdict(self.model.binding))
            self.journal.save(adapter._recovery_key, value)
        return adapter, value

    def test_legacy_current_binding_preserves_pending_and_diagnostics_then_migrates(self):
        for pending in (False, True):
            with self.subTest(pending=pending):
                original, value = self.saved(legacy=True, pending=pending)
                restored = self.adapter()
                self.assertFalse(restored._recovery_bad)
                self.assertEqual(restored._pending_work, value["pending"])
                self.assertEqual(restored.recovery_record, value["diagnostic"])
                self.assertEqual(restored._suspicion_k, 2)
                self.assertEqual([{k: v for k, v in m.items() if k != "until"} for m in restored._monitors], value["monitors"])
                self.assertEqual(restored.snapshot().quarantine is not None, pending)
                restored._save_recovery()
                migrated = self.journal.load(original._recovery_key)
                self.assertNotEqual(migrated["binding"], value["binding"])
                self.assertEqual(migrated, dict(value, binding=migrated["binding"], epoch=restored._quarantine_epoch))

    def test_display_names_and_config_flags_keep_pending_recovery(self):
        original, value = self.saved(pending=True)
        renamed = replace(self.model.binding, elements=tuple(replace(e, name="Renamed") for e in self.model.binding.elements))
        restored = self.adapter(renamed, replace(self.config, house_enabled=True, listed_only=True, fallback=True))
        self.assertFalse(restored._recovery_bad)
        self.assertEqual(restored._pending_work, value["pending"])
        self.assertEqual(restored._suspicion_k, 2)
        self.assertEqual(restored.recovery_record, value["diagnostic"])
        restored._save_recovery()
        self.assertEqual(self.journal.load(original._recovery_key)["binding"], value["binding"])

    def test_legacy_display_name_mismatch_is_not_guessed(self):
        original, value = self.saved(legacy=True, pending=True)
        binding = replace(self.model.binding, elements=tuple(replace(e, name="Renamed") for e in self.model.binding.elements))
        restored = self.adapter(binding)
        self.assertTrue(restored._recovery_bad)
        self.assertIsNotNone(restored.snapshot().quarantine)
        self.assertEqual(self.journal.load(original._recovery_key), value)

    def test_physical_changes_refuse_both_formulas(self):
        for legacy in (False, True):
            for change in ("area", "device", "service", "channels", "strip_order"):
                with self.subTest(legacy=legacy, change=change):
                    original, value = self.saved(legacy=legacy, pending=True)
                    binding = self.model.binding
                    if change in ("device", "service"):
                        binding = replace(binding, elements=(replace(binding.elements[0], **{change: resource_id(999)}),) + binding.elements[1:])
                    elif change == "area":
                        binding = replace(binding, area=resource_id(999))
                    elif change == "channels":
                        binding = replace(binding, channels=((99, 0),) + binding.channels[1:])
                    else:
                        binding = replace(binding, strip_order=tuple(reversed(binding.strip_order)))
                    restored = self.adapter(binding)
                    self.assertTrue(restored._recovery_bad)
                    self.assertIsNotNone(restored.snapshot().quarantine)
                    self.assertEqual(self.journal.load(original._recovery_key), value)


class RuntimeBindings(unittest.TestCase):
    def setUp(self):
        self.files, self.clock = Files(), Clock()
        self.addCleanup(self.files.close)
        recovery = self.files.root / "hue-recovery"
        recovery.mkdir(mode=0o700)
        self.row = light("area", "hue", index=2)
        self.row["devices"] = [dict(mac=HueTLSFake.bridge_mac)]
        self.row["options"] = dict(bridge_id=HueTLSFake.bridge_id, bridge_mac=HueTLSFake.bridge_mac,
            recovery_directory=str(recovery), binding=json.loads(json.dumps(asdict(HueBridgeFake().binding))))
        listed = light(listed=True)
        listed["devices"][0] = dict(mac="02:00:00:00:10:01")
        self.files.value["lights"] = [listed, self.row]

    def factory(self):
        runtime = SimpleNamespace(config=self.files.config(), clock=self.clock)
        return v3.AdapterFactory(runtime), runtime.config.lights[1]

    def test_exact_old_hue_manifests_migrate_preserving_ledgers_and_allow_renames(self):
        for manifest_version in (1, 2, 3):
            with self.subTest(manifest_version=manifest_version):
                # Each variant owns an independent fake output directory.
                self.row["id"] = "area-" + str(manifest_version)
                factory, row = self.factory()
                directory, _ = factory.directory(row)
                binding_file = directory / "binding.json"
                old_identity = dict(factory._binding(row), binding=row.options["binding"])
                old_route = revision(dict(old_identity, mode="direct"))
                if manifest_version == 1:
                    saved = dict(binding=old_route)
                    ledger = directory / "recovery.json"
                elif manifest_version == 3:
                    saved = dict(version=2, binding=revision(old_identity), journals=[],
                        legacy=dict(route="direct", binding=old_route))
                    ledger = directory / "recovery.json"
                else:
                    saved = dict(version=2, binding=revision(old_identity), journals=["direct/recovery"], legacy=None)
                    ledger = directory / "routes/direct/recovery.json"
                    ledger.parent.mkdir(parents=True, mode=0o700)
                v3._atomic(binding_file, saved)
                v3._atomic(ledger, dict(pending=[dict(unresolved=True)], incidents=[dict(k=2)]))
                before = ledger.read_bytes()
                factory.directory(row)
                migrated = json.loads(binding_file.read_bytes())
                self.assertEqual(migrated["binding"], revision(factory._binding(row)))
                self.assertNotEqual(migrated["binding"], saved["binding"])
                self.assertEqual(ledger.read_bytes(), before)
                for e in self.row["options"]["binding"]["elements"]:
                    e["name"] = "Renamed"
                factory, row = self.factory()
                factory.directory(row)
                self.assertEqual(json.loads(binding_file.read_bytes()), migrated)
                self.assertEqual(ledger.read_bytes(), before)

    def test_legacy_hue_manifest_with_different_physical_binding_is_refused(self):
        factory, row = self.factory()
        directory, _ = factory.directory(row)
        path = directory / "binding.json"
        old_identity = dict(factory._binding(row), binding=row.options["binding"])
        v3._atomic(path, dict(version=2, binding=revision(old_identity), journals=["direct/recovery"], legacy=None))
        before = path.read_bytes()
        self.row["options"]["binding"]["elements"][0]["device"] = resource_id(999)
        factory, row = self.factory()
        with self.assertRaises(v3.BindingMismatch):
            factory.directory(row)
        self.assertEqual(path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
