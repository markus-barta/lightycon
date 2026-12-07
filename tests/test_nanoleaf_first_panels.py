"""First Canvas membership commissioning; strict fakes and private temp state."""

from copy import deepcopy
from dataclasses import asdict, replace
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from service import v3_runtime as v3
from service.adapters import nanoleaf as nl
from service.adapters.base import DispatchContext
from service.adapters.ha_recovery import empty_journal
from fakes.nanoleaf_fake import NanoleafFake
from test_v3_runtime import Clock, Files, light


class PanelFixture:
    def setUp(self):
        self.files, self.clock = Files(), Clock()
        self.addCleanup(self.files.close)
        self.fake = NanoleafFake(self.clock, authorized=False)
        self.row = light("probe", "nanoleaf", index=3)
        direct = dict(route="direct", endpoint=self.row.pop("endpoint"))
        token = self.files.root / "ha-authority"
        token.write_bytes(b"synthetic-private-material")
        token.chmod(0o600)
        ha = dict(route="ha", endpoint=dict(address="127.0.0.1", port=18123), credential_file=str(token),
                  ha=dict(entities=["light.reference"], reviewed=True, profile="nanoleaf", user="reference"))
        self.row["routes"] = [direct, ha]
        self.files.value["lights"] = [light(listed=True), self.row]
        self.runtime = None
        self.addCleanup(self.close)
        guard = patch.object(nl, "SocketHTTPTransport", side_effect=self.transport)
        guard.start()
        self.addCleanup(guard.stop)
        guard = patch("socket.socket", side_effect=AssertionError("fake only; no device sockets"))
        guard.start()
        self.addCleanup(guard.stop)
        self.manifest = self.files.state / "lights/probe/binding.json"
        self.direct = self.files.state / "lights/probe/routes/direct/recovery.json"
        self.ha = self.files.state / "lights/probe/routes/ha/recovery.json"
        self.authority = self.files.state / "lights/probe/credentials/authority"

    def transport(self, address, port):
        self.assertEqual((address, port), ("127.0.0.1", 10003))
        return self.fake

    def context(self):
        return DispatchContext(self.clock().mono + 30, lambda: True)

    def factory(self, *, accept_first_panels=True):
        self.assertIsNone(self.runtime)
        self.runtime = SimpleNamespace(config=self.files.config(), clock=self.clock,
            resources=[], adapters=[], journal_context=None, foreign=lambda *a, **k: None)
        factory = (v3.AdapterFactory(self.runtime) if accept_first_panels else
                   v3.AdapterFactory(self.runtime, accept_first_panels=False))
        factory.builders["nanoleaf"] = lambda row: factory.nanoleaf(row, wait=self.clock.advance)
        return factory, self.runtime.config.lights[1]

    def close(self):
        if self.runtime is not None:
            try:
                for adapter in reversed(self.runtime.adapters):
                    adapter.close()
            finally:
                for close in reversed(self.runtime.resources):
                    close()
                self.runtime = None

    def prepared(self, *, null=False, legacy=False):
        factory, row = self.factory()
        adapter = factory.build(row)
        self.assertIsNone(adapter.pairing_start(context=self.context()).error)
        self.fake.button()
        adapter.pairing_tick()
        self.assertTrue(adapter.pairing_status())
        adapter._ordinal, adapter._epoch_number, adapter._close_through = 7, 3, 7
        adapter._suspicions, adapter._last_suspicion = 2, self.clock().wall - 100
        adapter._recovery_events = [dict(code="nanoleaf-suspected-late-write", light="probe", k=2, epoch=3)]
        self.close()
        self.ha.parent.mkdir(mode=0o700)
        v3._atomic(self.ha, None if null else empty_journal())
        stored = json.loads(self.manifest.read_bytes())
        v3._atomic(self.manifest, dict(stored, journals=["direct/recovery", "ha/recovery"]))
        if null:
            v3._atomic(self.direct, None)
        elif legacy:
            value = json.loads(self.direct.read_bytes())
            value["binding"] = v3.revision([asdict(adapter.config), "direct", []])
            v3._atomic(self.direct, value)
        self.fake.auth_requests = 0
        self.fake.requests.clear()
        return json.loads(self.direct.read_bytes())

    def snapshot(self):
        root = self.files.state / "lights/probe"
        return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    def membership(self):
        self.row["options"] = dict(panels=[11, 12], verified_canvas=True)


class FirstPanelsTests(PanelFixture, unittest.TestCase):
    def test_paired_idle_direct_and_ha_keep_authority_history_and_restart_idempotently(self):
        old = self.prepared()
        before = self.snapshot()
        manifest = json.loads(before["binding.json"])
        self.membership()
        for restart in range(2):
            factory, row = self.factory()
            adapter = factory.build(row)
            self.assertIsInstance(adapter, nl.NanoleafAdapter)
            self.assertIsNone(adapter.quarantine_status())
            self.assertEqual((adapter._ordinal, adapter._epoch_number, adapter._close_through), (7, 3, 7))
            self.assertEqual((adapter._suspicions, adapter._last_suspicion), (2, old["last_suspicion"]))
            self.assertEqual(adapter._recovery_events, old["events"])
            self.assertEqual(self.authority.read_bytes(), before["credentials/authority"])
            self.assertEqual(self.ha.read_bytes(), before["routes/ha/recovery.json"])
            current = json.loads(self.manifest.read_bytes())
            self.assertEqual(current, dict(manifest, binding=v3.revision(factory._binding(row))))
            self.assertNotEqual(current["binding"], manifest["binding"])
            if restart == 0:
                # Acceptance rewrites only the manifest; persistence is the
                # owning adapter's later responsibility.
                self.assertEqual(self.direct.read_bytes(), before["routes/direct/recovery.json"])
            self.assertIsNone(adapter.refresh("health", context=self.context()).error)
            self.assertTrue(adapter.pairing_status())
            self.close()
            saved = json.loads(self.direct.read_bytes())
            self.assertEqual(saved, dict(old, binding=adapter._recovery_binding()))
        self.assertEqual(self.fake.auth_requests, 0)
        self.assertTrue(all(method == "GET" for method, _, _ in self.fake.requests))

    def test_null_ledgers_on_both_routes_are_accepted(self):
        self.prepared(null=True)
        self.membership()
        factory, row = self.factory()
        adapter = factory.build(row)
        self.assertIsInstance(adapter, nl.NanoleafAdapter)
        self.assertIsNone(adapter.quarantine_status())
        self.assertEqual(self.direct.read_bytes(), b"null")
        self.assertEqual(self.ha.read_bytes(), b"null")
        self.assertEqual(self.fake.auth_requests, 0)

    def test_non_idle_or_unreadable_listed_ledgers_refuse_without_changing_bytes(self):
        self.prepared()
        self.membership()
        idle = self.snapshot()
        cases = ("work", "epoch", "monitor", "ha-pending", "ha-backoff", "ha-quarantined",
                 "ha-diagnostic", "extra-direct", "extra-ha", "malformed-ledger")
        for case in cases:
            with self.subTest(case=case):
                for name, raw in idle.items():
                    (self.manifest.parent / name).write_bytes(raw)
                path = self.ha if case.startswith("ha-") else self.direct
                value = json.loads(path.read_bytes())
                if case in ("work", "epoch", "monitor"):
                    value[case] = [dict(unresolved=True)] if case == "work" else dict(unresolved=True)
                elif case == "ha-pending":
                    value["pending"] = {"1": dict(service="turn_on", body=dict(entity_id=["light.reference"]), outcome="uncertain")}
                elif case == "ha-backoff":
                    value["backoff"].update(k=1, last_suspicion_wall=self.clock().wall, normal_window=10, active=True)
                elif case == "ha-quarantined":
                    value.update(epoch=1, quarantined=True)
                elif case == "ha-diagnostic":
                    value["cleared"] = dict(mode="proof", epoch=0, profile="nanoleaf", commands=[],
                        baseline={"light.reference": dict(state="on", attributes={})},
                        diagnostic_until_wall=self.clock().wall + 10)
                elif case.startswith("extra-"):
                    route = case.split("-")[1]
                    path = self.manifest.parent / "routes" / route / "audit.json"
                    value = json.loads((self.direct if route == "direct" else self.ha).read_bytes())
                    if route == "direct":
                        value["work"] = [dict(unresolved=True)]
                    else:
                        value.update(epoch=1, quarantined=True)
                    stored = json.loads(self.manifest.read_bytes())
                    v3._atomic(self.manifest, dict(stored, journals=stored["journals"] + [route + "/audit"]))
                if case == "malformed-ledger":
                    path.write_bytes(b"invalid json")
                else:
                    v3._atomic(path, value)
                before = self.snapshot()
                factory, row = self.factory()
                with self.assertRaises(v3.BindingMismatch):
                    factory.directory(row)
                self.assertIs(type(factory.build(row)), v3.InertAdapter)
                self.close()
                self.assertEqual(self.snapshot(), before)

    def test_only_first_membership_with_identical_fields_and_valid_manifest_is_accepted(self):
        self.prepared()
        idle = self.snapshot()
        cases = ("changed", "removed", "endpoint", "device", "output", "ha-user", "legacy",
                 "names", "duplicate", "version", "extra-field")
        original_row = deepcopy(self.row)
        for case in cases:
            with self.subTest(case=case):
                for name, raw in idle.items():
                    (self.manifest.parent / name).write_bytes(raw)
                self.row.clear()
                self.row.update(deepcopy(original_row))
                self.membership()
                factory, row = self.factory()
                stored = json.loads(self.manifest.read_bytes())
                if case in ("changed", "removed"):
                    old = replace(row, options=dict(row.options, panels=[11, 19]))
                    stored["binding"] = v3.revision(factory._binding(old))
                    if case == "removed":
                        self.row.pop("options")
                elif case == "endpoint":
                    self.row["routes"][0]["endpoint"]["port"] += 1
                elif case == "device":
                    self.row["devices"] = [dict(mac="02:00:00:00:00:04")]
                elif case == "output":
                    self.row["physical_outputs"] = ["other-output"]
                elif case == "ha-user":
                    self.row["routes"][1]["ha"]["user"] = "other"
                elif case == "legacy":
                    stored["legacy"] = dict(route="direct", binding="old")
                elif case == "names":
                    stored["journals"] = ["direct/../recovery"]
                elif case == "duplicate":
                    stored["journals"] *= 2
                elif case == "version":
                    stored["version"] = 1
                else:
                    stored["extra"] = True
                self.close()
                v3._atomic(self.manifest, stored)
                before = self.snapshot()
                factory, row = self.factory()
                with self.assertRaises(v3.BindingMismatch):
                    factory.directory(row)
                self.assertIs(type(factory.build(row)), v3.InertAdapter)
                self.close()
                self.assertEqual(self.snapshot(), before)

    def test_operator_flag_refuses_first_membership_without_manifest_write(self):
        self.prepared()
        before = self.snapshot()
        self.membership()
        factory, row = self.factory(accept_first_panels=False)
        with self.assertRaises(v3.BindingMismatch):
            factory.directory(row)
        self.assertEqual(self.snapshot(), before)

    def test_first_membership_with_house_enabled_flip_refuses_without_writing(self):
        self.prepared(legacy=True)
        before = self.snapshot()
        self.membership()
        self.row["house_enabled"] = True
        factory, row = self.factory()
        with self.assertRaises(v3.BindingMismatch):
            factory.directory(row)
        self.assertIs(type(factory.build(row)), v3.InertAdapter)
        self.close()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.fake.requests, [])
        self.assertEqual(self.fake.auth_requests, 0)

    def test_first_membership_with_fallback_flip_refuses_without_writing(self):
        self.prepared(legacy=True)
        before = self.snapshot()
        self.membership()
        factory, row = self.factory()
        # Fallback is an AdapterConfig flag, not a runtime JSON field.
        row = replace(row, public=replace(row.public,
            adapter=replace(row.public.adapter, fallback=True)))
        with self.assertRaises(v3.BindingMismatch):
            factory.directory(row)
        self.assertIs(type(factory.build(row)), v3.InertAdapter)
        self.close()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.fake.requests, [])
        self.assertEqual(self.fake.auth_requests, 0)

    def test_first_membership_adopts_exact_legacy_empty_membership_journal(self):
        old = self.prepared(legacy=True)
        self.membership()
        factory, row = self.factory()
        adapter = factory.build(row)
        self.assertIsInstance(adapter, nl.NanoleafAdapter)
        self.assertIsNone(adapter.quarantine_status())
        self.assertEqual(adapter._recovery_events, old["events"])
        self.assertEqual(json.loads(self.direct.read_bytes()), old)
        self.close()
        self.assertEqual(json.loads(self.direct.read_bytes()), dict(old, binding=adapter._recovery_binding()))

    def test_first_membership_physical_binding_ignores_nonphysical_flags(self):
        old = self.prepared()
        self.membership()
        self.row["house_enabled"] = True
        factory, row = self.factory()
        row = replace(row, public=replace(row.public, adapter=replace(row.public.adapter, fallback=True)))
        adapter = factory.build(row)
        self.assertIsInstance(adapter, nl.NanoleafAdapter)
        self.assertIsNone(adapter.quarantine_status())
        self.assertEqual(adapter._recovery_events, old["events"])
        self.assertEqual(json.loads(self.direct.read_bytes()), old)

    def test_crash_after_manifest_write_adopts_old_journal_then_persists_new_binding(self):
        old = self.prepared()
        self.membership()
        factory, row = self.factory()
        before = self.direct.read_bytes()
        factory.directory(row)  # Simulated crash: no adapter construction/persist.
        self.close()
        self.assertEqual(self.direct.read_bytes(), before)
        factory, row = self.factory()
        adapter = factory.build(row)
        self.assertIsNone(adapter.quarantine_status())
        self.assertEqual(adapter._recovery_events, old["events"])
        self.assertEqual((adapter._ordinal, adapter._suspicions), (7, 2))
        self.assertEqual(self.direct.read_bytes(), before)
        adapter._persist()
        self.assertEqual(json.loads(self.direct.read_bytes()), dict(old, binding=adapter._recovery_binding()))

    def test_idle_owning_journal_adoption_independently_of_manifest_acceptance(self):
        config = v3.AdapterConfig("probe", "nanoleaf")
        store = self.fake.recovery_store
        def create(panels, process):
            return nl.NanoleafAdapter(config, transport=self.fake, clock=self.clock,
                wait=self.clock.advance, reviewed_panels=panels, recovery_store=store, process_instance=process)
        before = create((), "before")
        before._ordinal, before._epoch_number, before._close_through = 7, 3, 7
        before._suspicions, before._last_suspicion = 2, self.clock().wall
        before._recovery_events = [dict(code="nanoleaf-suspected-late-write", light="probe", k=2, epoch=3)]
        before.close()
        original = store.load()
        after = create((11, 12), "after")
        self.assertIsNone(after.quarantine_status())
        self.assertEqual((after._ordinal, after._epoch_number, after._suspicions), (7, 3, 2))
        self.assertEqual(after._recovery_events, original["events"])
        self.assertEqual(store.load(), original)
        after.close()
        self.assertEqual(store.load(), dict(original, binding=after._recovery_binding(), process="after"))
        restarted = create((11, 12), "restarted")
        self.assertIsNone(restarted.quarantine_status())
        self.assertEqual((restarted._ordinal, restarted._epoch_number, restarted._suspicions), (7, 3, 2))
        restarted.close()

    def test_owning_adapter_quarantines_non_idle_empty_membership_and_other_rebinds(self):
        old = self.prepared()
        self.membership()
        factory, row = self.factory()
        factory.directory(row)
        self.close()
        for case in ("epoch", "work", "monitor", "missing-epoch", "missing-monitor", "bound-to-bound",
                     "bad-counter", "bad-event"):
            with self.subTest(case=case):
                value = deepcopy(old)
                if case in ("epoch", "work", "monitor"):
                    value[case] = [dict(unresolved=True)] if case == "work" else dict(unresolved=True)
                elif case.startswith("missing-"):
                    value.pop(case.split("-")[1])
                elif case == "bound-to-bound":
                    value["binding"] = v3.revision([{}, "direct", [11, 19]])
                elif case == "bad-counter":
                    value["ordinal"] = -1
                else:
                    value["events"][0]["code"] = "unrecognized"
                v3._atomic(self.direct, value)
                factory, row = self.factory()
                adapter = factory.build(row)
                self.assertIsInstance(adapter, nl.NanoleafAdapter)
                self.assertIsNotNone(adapter.quarantine_status())
                self.close()

    def test_house_participation_change_keeps_manifest_and_canvas_safety_state_on_restart(self):
        self.prepared()
        self.membership()
        factory, row = self.factory()
        adapter = factory.build(row)
        self.assertIsNone(adapter.quarantine_status())
        self.close()
        before = self.manifest.read_bytes(), self.authority.read_bytes(), self.direct.read_bytes()
        self.row["house_enabled"] = True
        factory, row = self.factory()
        adapter = factory.build(row)
        self.assertIsInstance(adapter, nl.NanoleafAdapter)
        self.assertIsNone(adapter.quarantine_status())
        saved = json.loads(before[2])
        self.assertEqual((adapter._ordinal, adapter._epoch_number, adapter._close_through), (7, 3, 7))
        self.assertEqual((adapter._suspicions, adapter._last_suspicion), (2, saved["last_suspicion"]))
        self.assertEqual(adapter._recovery_events, saved["events"])
        self.assertEqual((self.manifest.read_bytes(), self.authority.read_bytes(), self.direct.read_bytes()), before)
        self.assertEqual(self.fake.auth_requests, 0)


if __name__ == "__main__":
    unittest.main()
