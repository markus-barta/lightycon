"""Owning-module admission, bridge authority and independent route ledgers."""

from copy import deepcopy
import json
import types
import unittest
from unittest.mock import patch

from service import farbspiel, v3_runtime as v3
from service.adapters.base import DispatchResult, PairingReply
from service.adapters.lametric_sky_ha import LaMetricSkyHAAdapter
from test_v3_runtime import Clock, Files, ObservedAdapter, light

HUE_AUTHORITY = b'{"application_key":"synthetic-fixture","client_key":"00000000000000000000000000000000"}'

class ModuleAdapter(ObservedAdapter):
    runtime_manages_refresh = True

    def set_on_foreign(self, callback):
        self.callback = callback

    def set_on_foreign_summary(self, callback):
        self.summary_callback = callback

    def acknowledge_foreign_detection(self, sequence):
        self.acknowledged_sequence = sequence

    def tick(self, *, context):
        self.context = context
        return DispatchResult("accepted")

    def apply_step(self, settings, phase, *, programs, context):
        return DispatchResult("not-sent", error="unsupported")

    def pendant_snapshot(self):
        return dict(mqtt="connected", lamps=dict(up="unknown", down="unknown"), sent=None)

    def correct_bare_on(self, lamp, *, context):
        return DispatchResult("not-sent", error="unsupported")


class RuntimeSeams(unittest.TestCase):
    def setUp(self):
        self.files, self.clock = Files(), Clock()
        self.built = []
        self.addCleanup(self.files.close)

    def optional(self, module, builder):
        original = v3.importlib.import_module
        def load(name):
            if name == "service.adapters." + module:
                return types.SimpleNamespace(build_runtime_adapter=builder)
            return original(name)
        return patch.object(v3.importlib, "import_module", load)

    def runtime(self):
        runtime = v3.Runtime(self.files.config(), producer=farbspiel, clock=self.clock)
        self.addCleanup(runtime.close)
        return runtime

    def pendant(self, mutate):
        self.files.value["lights"][0]["listed_only"] = False
        built = []
        def builder(context):
            adapter = ModuleAdapter(context.row.public.adapter, context.clock)
            mutate(adapter)
            built.append(adapter)
            self.built.append(adapter)
            return adapter
        with self.optional("pendant", builder):
            runtime = self.runtime()
        return runtime, built[0]

    def refusal(self, mutate):
        with self.assertRaises(v3.ConfigurationError) as caught:
            self.pendant(mutate)
        self.assertFalse((self.files.state / "lights/pendant").exists())
        self.assertTrue(self.built[-1].closed)
        return caught.exception

    def test_refuses_missing_foreign_setter(self):
        self.refusal(lambda a: setattr(a, "set_on_foreign", None))

    def test_refuses_missing_foreign_summary_setter(self):
        self.refusal(lambda a: setattr(a, "set_on_foreign_summary", None))

    def test_refuses_foreign_summary_setter_with_wrong_signature_or_failed_wiring(self):
        self.refusal(lambda a: setattr(a, "set_on_foreign_summary", lambda: None))
        def fail(callback):
            raise RuntimeError("synthetic-private-diagnostic")
        self.refusal(lambda a: setattr(a, "set_on_foreign_summary", fail))

    def test_refuses_foreign_setter_that_cannot_be_wired(self):
        def fail(callback):
            raise RuntimeError("synthetic-private-diagnostic")
        self.refusal(lambda a: setattr(a, "set_on_foreign", fail))

    def test_refuses_missing_tick(self):
        self.refusal(lambda a: setattr(a, "tick", None))

    def test_refuses_tick_without_context_keyword(self):
        self.refusal(lambda a: setattr(a, "tick", lambda: DispatchResult("accepted")))

    def test_refuses_tick_with_positional_only_context(self):
        def tick(context, /):
            return DispatchResult("accepted")
        self.refusal(lambda a: setattr(a, "tick", tick))

    def test_refuses_tick_requiring_another_argument(self):
        self.refusal(lambda a: setattr(a, "tick", lambda required, *, context: DispatchResult("accepted")))

    def test_refuses_a_different_clock(self):
        self.refusal(lambda a: setattr(a, "clock", Clock()))

    def test_refuses_a_missing_clock(self):
        self.refusal(lambda a: delattr(a, "clock"))

    def test_refuses_missing_native_pendant_methods(self):
        for method in ("apply_step", "pendant_snapshot", "correct_bare_on", "acknowledge_foreign_detection"):
            with self.subTest(method=method):
                self.refusal(lambda a: setattr(a, method, None))

    def test_refuses_foreign_acknowledgement_with_wrong_signature_value_free(self):
        for method in (lambda: None, lambda *, sequence: None, lambda sequence, required: None):
            with self.subTest(method=method):
                error = self.refusal(lambda a: setattr(a, "acknowledge_foreign_detection", method))
                self.assertEqual(str(error), "invalid v3 configuration field=adapter check=adapter-refused")
                self.assertIsNone(error.__cause__)
                self.assertIsNone(error.__context__)

    def test_admitted_tick_receives_absolute_context_and_wired_foreign_callback(self):
        runtime, adapter = self.pendant(lambda a: None)
        self.clock.advance(7)
        runtime.scheduler.work("pendant")
        self.assertIs(runtime.registry.get("pendant").adapter, adapter)
        self.assertEqual(adapter.context.deadline, 10)
        self.assertTrue(adapter.context.is_current())
        p = runtime.api.playbacks["pendant"]
        p.update(running=True, started_at=self.clock().wall)
        adapter.callback()
        runtime.process_events()
        self.assertFalse(p["running"])
        self.assertEqual(p["last_end"]["reason"], "foreign")
        runtime.scheduler.close()
        self.assertFalse(adapter.context.is_current())

    def test_scheduler_logs_actual_tick_refusals_with_bounded_public_context(self):
        for error in ("deadline-exceeded", "unsupported"):
            with self.subTest(error=error):
                runtime, adapter = self.pendant(lambda a: setattr(a, "tick",
                    lambda *, context: DispatchResult("not-sent", error=error)))
                with patch.object(v3.LOGGER, "warning") as log:
                    for second in range(60):
                        self.clock.now = second
                        runtime.scheduler.work("pendant")
                    line = f"v3-scheduler-refused light=pendant surface=tick error={error}"
                    self.assertEqual(log.call_args_list, [unittest.mock.call(line)])
                    self.clock.now = 60
                    runtime.scheduler.work("pendant")
                    self.assertEqual(log.call_args_list, [unittest.mock.call(line)] * 2)
                self.assertEqual(runtime.scheduler.errors, 0)
                if error == "deadline-exceeded":
                    self.assertNotIn(("pendant", "tick"), runtime.scheduler.due)
                runtime.close()

    def test_scheduler_logs_tick_exceptions_without_private_diagnostics(self):
        def fail(*, context):
            raise TypeError("synthetic-private-diagnostic")
        runtime, _ = self.pendant(lambda a: setattr(a, "tick", fail))
        with patch.object(v3.LOGGER, "warning") as log:
            for second in range(60):
                self.clock.now = second
                runtime.scheduler.work("pendant")
        self.assertEqual(log.call_args_list, [unittest.mock.call(
            "v3-scheduler-error light=pendant surface=tick error=internal")])
        self.assertGreater(runtime.scheduler.errors, 0)
        self.assertEqual(len(runtime.scheduler.log_after), 1)

    def hue_inventory(self):
        first, second = light("area", "hue", index=2), light("area-two", "hue", index=3)
        second["endpoint"] = deepcopy(first["endpoint"])
        self.files.value["lights"] = [light(listed=True), first, second, light("other", "hue", index=4)]

    def hue_runtime(self):
        contexts = {}
        def builder(context):
            contexts[context.row.public.adapter.light] = context
            adapter = ModuleAdapter(context.row.public.adapter, context.clock)
            adapter.controller = context.controller()
            return adapter
        with self.optional("hue", builder):
            runtime = self.runtime()
        return runtime, contexts

    def test_hue_bridge_shares_credential_owner_api_permit_and_custody(self):
        self.hue_inventory()
        runtime, contexts = self.hue_runtime()
        first, second, other = (contexts[lid] for lid in ("area", "area-two", "other"))
        owner = first.row.public.adapter.credential_owner
        self.assertEqual(owner, second.row.public.adapter.credential_owner)
        self.assertNotEqual(owner, other.row.public.adapter.credential_owner)
        self.assertIs(first.controller(), second.controller())
        self.assertIs(first.custody(), second.custody())
        self.assertIsNot(first.custody(), other.custody())
        self.assertEqual(first.controller().owner, owner)
        self.assertEqual(set(runtime.api.controller_permits), {owner,
            other.row.public.adapter.credential_owner, "pendant"})
        custody = first.custody()
        self.assertEqual(custody.destination.parent.parent, self.files.state / "controllers")
        self.assertNotIn("area", custody.destination.parts)
        material = b'{"application_key":"synthetic-fixture","client_key":"00000000000000000000000000000000"}'
        self.assertTrue(custody(owner, material, deadline=3, is_current=lambda: True))
        self.assertEqual(second.custody().load(), material)
        self.assertIsNone(other.custody().load())
        self.assertEqual(custody.destination.stat().st_mode & 0o777, 0o600)
        self.assertEqual(custody.destination.parent.stat().st_mode & 0o777, 0o700)

    def test_hue_button_job_and_original_deadline_are_controller_scoped(self):
        self.hue_inventory()
        runtime, contexts = self.hue_runtime()
        jobs = []
        for lid in contexts:
            controller = contexts[lid].controller()
            def pairing_start(*, context, controller=controller):
                self.assertTrue(context.is_current())
                with controller.lock:
                    if controller.pairing_job is None:
                        controller.pairing_job = dict(deadline=self.clock().mono + 30)
                        jobs.append(controller.pairing_job)
                return DispatchResult("accepted", pairing=PairingReply(202, False))
            runtime.registry.get(lid).adapter.pairing_start = pairing_start
        def press(lid, counter):
            body = json.dumps(dict(contract_version=3, light=lid)).encode()
            return runtime.api.handle(dict(method="POST", path="/api/pairing/start", peer="127.0.0.1",
                headers=[("Host", "127.0.0.1"), ("Origin", "http://127.0.0.1"),
                    ("X-Farbspiel", "1"), ("Content-Type", "application/json"),
                    ("Content-Length", str(len(body))), ("X-Farbspiel-Op", "0123456789abcdef." + str(counter))], body=body))
        self.assertEqual(press("area", 5), (202, dict(contract_version=3, paired=False)))
        original = jobs[0]
        self.clock.advance(9)
        self.assertEqual(press("area-two", 4), (409, dict(error="stale")), "one API pairing lane per bridge")
        self.assertEqual(press("area-two", 6)[0], 202)
        self.assertIs(contexts["area-two"].controller().pairing_job, original)
        self.assertEqual(original["deadline"], 30)
        runtime.registry.get("area").adapter.close()
        self.assertEqual(press("area-two", 7)[0], 202)
        self.assertIs(contexts["area-two"].controller().pairing_job, original)
        self.assertEqual(press("other", 1)[0], 202)
        self.assertIsNot(contexts["other"].controller().pairing_job, original)
        self.assertEqual(len(jobs), 2)

    def test_hue_custody_survives_removal_of_either_area_and_restart(self):
        for removed in ("area", "area-two"):
            with self.subTest(removed=removed):
                self.hue_inventory()
                runtime, contexts = self.hue_runtime()
                custody = contexts[removed].custody()
                self.assertTrue(custody(custody.owner, HUE_AUTHORITY,
                                       deadline=3, is_current=lambda: True))
                before = custody.destination.read_bytes()
                runtime.close()
                self.files.value["lights"] = [r for r in self.files.value["lights"] if r["id"] != removed]
                runtime, contexts = self.hue_runtime()
                remaining = contexts["area-two" if removed == "area" else "area"].custody()
                self.assertEqual(remaining.destination, custody.destination)
                self.assertEqual(remaining.load(), before)
                runtime.close()

    def test_hue_source_is_shared_independently_of_area_order(self):
        self.hue_inventory()
        source = self.files.root / "authority"
        source.write_bytes(HUE_AUTHORITY)
        source.chmod(0o600)
        self.files.value["lights"][2]["credential_file"] = str(source)
        runtime, contexts = self.hue_runtime()
        self.assertEqual(contexts["area"].custody().load(), HUE_AUTHORITY)
        self.assertIs(contexts["area"].custody(), contexts["area-two"].custody())

    def test_hue_conflicting_sources_refuse_before_any_state_write(self):
        self.hue_inventory()
        for row in self.files.value["lights"][1:3]:
            row["credential_file"] = str(self.files.root / (row["id"] + "-authority"))
        with self.assertRaises(v3.ConfigurationError):
            self.files.config()
        self.assertEqual(list(self.files.state.iterdir()), [])

    def sky_inventory(self):
        row = light("sky", "lametric-sky", index=2)
        direct = dict(route="direct", endpoint=row.pop("endpoint"))
        token = self.files.root / "ha-authority"
        token.write_bytes(b"synthetic-private-material")
        token.chmod(0o600)
        ha = dict(route="ha", endpoint=dict(address="127.0.0.1", port=18123), credential_file=str(token),
                  ha=dict(entities=["light.reference"], reviewed=True, profile="nanoleaf", user="reference_user"))
        row["routes"] = [direct, ha]
        self.files.value["lights"][1] = row
        return row

    def test_sky_module_builds_declared_ha_route_with_shared_budget_and_separate_journal(self):
        self.sky_inventory()
        built = []
        def builder(context):
            direct = context.journal()
            ha = context.route_adapter("ha")
            self.assertIs(ha, context.route_adapter("ha"))
            built.append((context, direct, ha))
            return ModuleAdapter(context.row.public.adapter, context.clock)
        with self.optional("lametric_sky", builder):
            runtime = self.runtime()
        context, direct, ha = built[0]
        self.assertIsInstance(ha, LaMetricSkyHAAdapter)
        self.assertEqual(ha.config.mode, "home-assistant")
        self.assertEqual(context.row.public.adapter.mode, "direct")
        self.assertEqual(ha.client._io._port, 18123)
        self.assertEqual(ha.client.binding.entities, ("light.reference",))
        self.assertIs(ha.client._budget, runtime.ha_budget)
        self.assertIs(ha.clock, self.clock)
        self.assertEqual(ha.client._io._token_file, str(self.files.root / "ha-authority"))
        self.assertEqual(direct.path.parent.name, "direct")
        self.assertTrue((direct.path.parent.parent / "ha/recovery.json").exists())
        self.assertIsNone(direct.load())
        runtime.close()
        self.assertTrue(ha.client._closed)

    def test_sky_helper_refuses_missing_or_unreviewed_ha_route_without_state(self):
        row = self.sky_inventory()
        original = deepcopy(row["routes"])
        for routes in (original[:1], [original[0], dict(original[1],
                ha=dict(original[1]["ha"], reviewed=False))]):
            with self.subTest(routes=len(routes)):
                # Each refusal has its own inventory, rather than changing a
                # previously retained physical binding between subtests.
                self.files = Files()
                self.addCleanup(self.files.close)
                self.files.value["lights"][1] = dict(row, routes=routes)
                seen = []
                def builder(context):
                    seen.append(context.route_adapter("ha"))
                    return ModuleAdapter(context.row.public.adapter, context.clock)
                with self.optional("lametric_sky", builder):
                    runtime = self.runtime()
                self.assertEqual(seen[-1].truth().connection["blocked"], "ha-unbound")
                self.assertFalse((self.files.state / "lights/sky/routes/ha").exists())
                runtime.close()

    def test_initial_route_change_preserves_and_reopens_each_ledger(self):
        row = self.sky_inventory()
        journals = []
        def builder(context):
            journals.append(context.journal())
            return ModuleAdapter(context.row.public.adapter, context.clock)
        with self.optional("lametric_sky", builder):
            runtime = self.runtime()
            direct = journals[-1].path
            before = direct.read_bytes()
            runtime.close()
            row["route"] = "ha"
            runtime = self.runtime()
            self.assertIsInstance(runtime.registry.get("sky").adapter, LaMetricSkyHAAdapter)
            ha = direct.parent.parent / "ha/recovery.json"
            self.assertTrue(ha.exists())
            self.assertNotEqual(ha.read_bytes(), before)
            self.assertEqual(direct.read_bytes(), before)
            runtime.close()
            row["route"] = "direct"
            runtime = self.runtime()
            self.assertIs(type(runtime.registry.get("sky").adapter), ModuleAdapter)
            self.assertIsNone(journals[-1].load())

    def test_missing_used_route_journal_is_never_reinitialized(self):
        self.sky_inventory()
        with self.optional("lametric_sky", lambda c: (c.journal(), ModuleAdapter(c.row.public.adapter, c.clock))[1]):
            runtime = self.runtime()
            runtime.close()
            path = self.files.state / "lights/sky/routes/direct/recovery.json"
            path.unlink()  # Deliberately corrupt this test's own temporary ledger.
            with self.assertRaises(v3.ConfigurationError):
                self.runtime()
            self.assertFalse(path.exists())

    def test_missing_used_route_directory_is_never_reinitialized(self):
        self.sky_inventory()
        with self.optional("lametric_sky", lambda c: (c.journal(), ModuleAdapter(c.row.public.adapter, c.clock))[1]):
            runtime = self.runtime()
            runtime.close()
            directory = self.files.state / "lights/sky/routes/direct"
            retained = self.files.root / "retained-direct"
            directory.rename(retained)
            with self.assertRaises(v3.ConfigurationError):
                self.runtime()
            self.assertFalse((directory / "recovery.json").exists())
            self.assertTrue((retained / "recovery.json").exists())

    def test_legacy_ledger_stays_in_place_when_initial_route_changes(self):
        row = self.sky_inventory()
        # Captured from the pre-r6 runtime for this synthetic two-route binding.
        fingerprint = "067668e219ae9a90e37b03b2f5cfc74fdb66a21d8683efa41d3103c5bd1d1f61"
        directory = self.files.state / "lights/sky"
        directory.mkdir(mode=0o700, parents=True)
        directory.parent.chmod(0o700)
        for name, value in (("binding.json", dict(binding=fingerprint)),
                            ("recovery.json", None)):
            path = directory / name
            path.write_text(json.dumps(value))
            path.chmod(0o600)
        before = (directory / "recovery.json").read_bytes()
        row["route"] = "ha"
        runtime = self.runtime()
        self.assertIsInstance(runtime.registry.get("sky").adapter, LaMetricSkyHAAdapter)
        self.assertTrue((directory / "routes/ha/recovery.json").exists())
        self.assertEqual((directory / "recovery.json").read_bytes(), before)
        runtime.close()
        row["route"] = "direct"
        journals = []
        def builder(context):
            journals.append(context.journal())
            return ModuleAdapter(context.row.public.adapter, context.clock)
        with self.optional("lametric_sky", builder):
            runtime = self.runtime()
        self.assertEqual(journals[0].path, directory / "recovery.json")
        self.assertIsNone(journals[0].load())
        binding = json.loads((directory / "binding.json").read_text())
        self.assertEqual(binding["legacy"], dict(route="direct", binding=fingerprint))

    def test_initial_route_change_cannot_bypass_other_route_recovery(self):
        row = self.sky_inventory()
        journal = []
        def builder(context):
            journal.append(context.journal(initial=dict(pending="unresolved")))
            return ModuleAdapter(context.row.public.adapter, context.clock)
        with self.optional("lametric_sky", builder):
            runtime = self.runtime()
        path = journal[0].path
        before = path.read_bytes()
        runtime.close()
        row["route"] = "ha"
        runtime = self.runtime()
        self.assertIs(type(runtime.registry.get("sky").adapter), v3.InertAdapter)
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse((path.parent.parent / "ha/recovery.json").exists())

    def test_ha_quarantine_also_fences_a_change_back_to_direct(self):
        row = self.sky_inventory()
        row["route"] = "ha"
        runtime = self.runtime()
        runtime.close()
        path = self.files.state / "lights/sky/routes/ha/recovery.json"
        value = json.loads(path.read_text())
        value.update(epoch=1, quarantined=True)
        path.write_text(json.dumps(value))
        before = path.read_bytes()
        row["route"] = "direct"
        with self.optional("lametric_sky", lambda c: ModuleAdapter(c.row.public.adapter, c.clock)):
            runtime = self.runtime()
        self.assertIs(type(runtime.registry.get("sky").adapter), v3.InertAdapter)
        self.assertEqual(path.read_bytes(), before)

    def test_idle_native_journals_allow_switching_but_unresolved_native_work_blocks_it(self):
        for kind, lid in (("wled", "strip"), ("nanoleaf", "panels")):
            with self.subTest(kind=kind):
                self.files = Files()
                self.addCleanup(self.files.close)
                row = self.sky_inventory()
                row.update(kind=kind, id=lid)
                row["routes"][1]["ha"]["profile"] = kind
                runtime = self.runtime()
                adapter = runtime.registry.get(lid).adapter
                # Persist the real adapter's idle schema without device I/O.
                if kind == "wled":
                    adapter._save_recovery()
                else:
                    adapter._persist()
                runtime.close()
                path = self.files.state / "lights" / lid / "routes/direct/recovery.json"
                before = path.read_bytes()
                row["route"] = "ha"
                runtime = self.runtime()
                self.assertIsNot(type(runtime.registry.get(lid).adapter), v3.InertAdapter)
                self.assertEqual(path.read_bytes(), before)
                runtime.close()
                value = json.loads(before)
                if kind == "wled":
                    value["pending"] = dict(unresolved=True)
                else:
                    value["work"] = [dict(unresolved=True)]
                path.write_text(json.dumps(value))
                before = path.read_bytes()
                runtime = self.runtime()
                self.assertIs(type(runtime.registry.get(lid).adapter), v3.InertAdapter)
                self.assertEqual(path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
