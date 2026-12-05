"""Reusable adapter conformance. Production workers supply make_adapter().

No real credentials, LAN access or service/farbspiel.py imports are involved.
Run with: python3 -m unittest discover -s tests -p 'test_adapter_interface.py'
"""

from dataclasses import replace
import unittest

from service.adapters.base import (
    Adapter, AdapterConfig, AdapterError, ColourFrame, EffectRef,
    Moment, PlaySettings, RouteObservation, Sample, connection_truth, revision,
)
from service.adapters.memory import (
    FakeHACore, ManualClock, MemoryAdapter, MemoryPairing, make_memory_adapter,
)
from service.lights import DeviceRef, LightConfig, LightRegistry


class ErrorAssertions:
    def assertRefused(self, word, action):
        with self.assertRaises(AdapterError) as caught:
            action()
        self.assertEqual(caught.exception.word, word)
        self.assertEqual(caught.exception.body(), {"error": word})
        self.assertEqual(str(caught.exception), word)


class AdapterConformance(ErrorAssertions):
    """Mixin: a worker's make_adapter(clock, listed_only) returns its injected fake.

    The fixture starts authorized, with no background I/O. It exposes its
    configured route and accepts explicitly scheduled refreshes synchronously.
    Workers additionally test their asynchronous dispatch/firmware boundary.
    """

    def setUp(self):
        self.clock = ManualClock()
        self.adapter = self.make_adapter(self.clock, False)
        self.adapter.refresh("health")

    def test_passive_details_never_trigger_refresh_or_output(self):
        self.assertIsInstance(self.adapter, Adapter)
        self.assertTrue(self.adapter.truth().paired)
        self.assertEqual(self.adapter.truth().state, "ready")
        self.assertFalse(self.adapter.capabilities().spatial)
        # A cold non-pendant frame detail is an exact null envelope.
        if self.adapter.config.adapter != "pendant":
            self.assertEqual(self.adapter.read_frame(), dict(contract_version=3,
                                                            light=self.adapter.config.light, frame=None))
        self.assertEqual(self.adapter.read_layout().envelope(self.adapter.config.light)["contract_version"], 3)
        self.assertEqual(set(self.adapter.read_effects().envelope(self.adapter.config.light)),
                         {"contract_version", "light", "effects"})

    def test_route_capability_ceilings(self):
        self.adapter.refresh("layout")
        self.adapter.refresh("effect-list")
        self.adapter.refresh("current")
        caps = self.adapter.capabilities()
        self.assertTrue(caps.on_off)
        self.assertTrue(caps.colour)
        if self.adapter.config.mode == "home-assistant":
            self.assertEqual((caps.spatial, caps.pairing, caps.transport), (False, "none", "ha-rest"))
            detail = self.adapter.read_layout()
            self.assertEqual((detail.status, detail.reason, detail.geometry, detail.path),
                             ("unsupported", "home-assistant", None, None))
        elif self.adapter.config.adapter in ("pendant", "hue"):
            self.assertFalse(caps.effects)

    def test_health_expiry_preserves_authorization(self):
        self.clock.advance(30)
        self.assertTrue(self.adapter.truth().reachable)
        self.clock.advance(.0001)
        self.assertEqual(self.adapter.truth().state, "offline")
        self.assertTrue(self.adapter.truth().paired)
        self.assertEqual(self.adapter.truth().connection["checked_at"], 1000)
        self.adapter.refresh("health")
        self.assertEqual(self.adapter.truth().state, "ready")

    def test_layout_validity_revision_and_copy(self):
        if self.adapter.config.mode == "home-assistant":
            return  # the unsupported branch is exercised by capability test
        self.adapter.refresh("layout")
        first = self.adapter.read_layout()
        self.assertEqual(first.status, "ready")
        first.path["points"].clear()
        self.assertTrue(self.adapter.read_layout().path["points"])
        digest = self.adapter.read_layout().revision
        self.clock.advance(900)
        self.assertEqual(self.adapter.read_layout().status, "ready")
        self.clock.advance(.0001)
        self.assertEqual((self.adapter.read_layout().status, self.adapter.read_layout().reason), ("stale", None))
        self.adapter.refresh("layout")
        self.assertEqual(self.adapter.read_layout().revision, digest)

    def test_effect_list_and_current_have_independent_windows(self):
        self.adapter.refresh("effect-list")
        effects = self.adapter.read_effects()
        if effects.status == "unsupported":
            self.assertRefused("unsupported", lambda: self.adapter.play_effect("wled:0", PlaySettings()))
            return
        self.adapter.refresh("current")
        effects = self.adapter.read_effects()
        self.assertEqual(effects.status, "ready")
        self.assertEqual(effects.current[0].effect, None)  # known none, not unknown
        self.assertRefused("bad-request", lambda: self.adapter.play_effect("unknown", PlaySettings()))
        self.clock.advance(30.0001)
        self.assertEqual(self.adapter.read_effects().status, "stale")
        self.adapter.refresh("health")
        # Stale/unknown current does not invalidate a fresh list selection.
        sent = self.adapter.play_effect(effects.items[0].id, PlaySettings())
        self.assertEqual(sent["samples"], [])
        self.assertIsNone(sent["sent"]["program"])
        self.assertEqual(sent["sent"]["effect"], {"id": effects.items[0].id, "name": effects.items[0].name})
        self.clock.advance(869.9999)
        self.adapter.refresh("health")
        self.adapter.refresh("current")
        self.assertEqual(self.adapter.read_effects().status, "ready")
        self.clock.advance(.0001)
        self.adapter.refresh("current")
        self.assertEqual(self.adapter.read_effects().status, "stale")
        self.assertRefused("cache-stale", lambda: self.adapter.play_effect(effects.items[0].id, PlaySettings()))

    def test_colour_batch_at_phase_and_frame_digest(self):
        self.adapter.refresh("layout")
        layout = self.adapter.read_layout()
        if self.adapter.config.mode == "home-assistant":
            points = ["entity:0", "entity:1"] if self.adapter.config.adapter == "pendant" else ["entity:0"]
        else:
            points = [point["id"] for point in layout.path["points"]]
        frame = ColourFrame(.125, PlaySettings(), tuple(Sample(point, {"hue": 90, "sat": 100}) for point in points), layout.revision)
        result = self.adapter.apply_colours(frame)
        self.assertEqual([sample["point"] for sample in result["samples"]], points)
        sent = dict(result["sent"])
        digest = sent.pop("frame")
        self.assertEqual(digest, revision(dict(sent=sent, samples=result["samples"])))
        self.assertEqual(set(sent), {"at", "route", "program", "effect", "brightness", "round",
                                     "offset", "transition", "plays", "direction", "confirmation"})
        self.assertRefused("bad-request", lambda: self.adapter.apply_colours(replace(frame, phase=1)))
        self.assertRefused("bad-request", lambda: self.adapter.apply_colours(replace(frame, samples=())))
        if self.adapter.config.adapter != "pendant":
            self.assertEqual(self.adapter.read_frame()["frame"], result)
            result["samples"].clear()
            self.assertTrue(self.adapter.read_frame()["frame"]["samples"])

    def test_listed_only_refuses_every_adapter_mutation(self):
        adapter = self.make_adapter(self.clock, True)
        adapter.refresh("health")
        adapter.refresh("layout")
        adapter.refresh("effect-list")
        self.assertEqual(adapter.truth().state, "listed-only")
        self.assertIsNone(adapter.truth().connection["active"])
        self.assertEqual(adapter.capabilities().public(), dict(on_off=False, colour=False,
                         effects=False, spatial=False, pairing="none", transport=None))
        for action in (lambda: adapter.set_power(False), lambda: adapter.set_power(True),
                       adapter.pairing_start, lambda: adapter.play_effect("invalid", PlaySettings()),
                       lambda: adapter.apply_colours(ColourFrame(0, PlaySettings(), ()))):
            self.assertRefused("listed-only", action)


def _suite(adapter, mode):
    class Case(AdapterConformance, unittest.TestCase):
        @staticmethod
        def make_adapter(clock, listed_only):
            return make_memory_adapter(adapter, mode=mode, clock=clock, listed_only=listed_only,
                                       verified_direct=True)
    Case.__name__ = "Conformance_" + adapter.replace("-", "_") + "_" + mode.replace("-", "_")
    return Case


for _adapter in ("pendant", "hue", "nanoleaf", "lametric-sky", "wled"):
    for _mode in ("direct", "home-assistant"):
        _case = _suite(_adapter, _mode)
        globals()[_case.__name__] = _case
del _case  # unittest must not collect the last class twice


class BoundaryTests(ErrorAssertions, unittest.TestCase):
    def test_ordered_truth_table(self):
        now = Moment(1000, 0)
        config = AdapterConfig("area", "hue")
        base = RouteObservation(selected="direct", direct_paired=True, direct_health=0)
        cases = [
            ({"listed_only": True}, dict(external_sync=True), "listed-only", True, True, "listed-only"),
            ({}, dict(external_sync=True, guard_known=False), "syncing", True, True, "syncing"),
            ({}, dict(guard_known=False, ambiguous=True), "offline", True, True, "sync-unknown"),
            ({}, dict(ambiguous=True), "offline", True, True, "ambiguous-command"),
            ({"mode": "home-assistant"}, dict(selected="home-assistant"), "unsupported", False, False, "ha-unbound"),
            ({"mode": "home-assistant"}, dict(selected="home-assistant", ha_bound=True), "needs-secret", False, False, "needs-secret"),
            ({}, dict(direct_paired=False), "unpaired", False, True, "not-paired"),
            ({}, dict(supported=False), "unsupported", True, True, "unsupported"),
            ({}, {}, "ready", True, True, None),
            ({}, dict(closing=True), "offline", True, False, "device-unreachable"),
            ({}, dict(direct_health=None), "offline", True, False, "device-unreachable"),
        ]
        for settings, changes, state, paired, reachable, blocked in cases:
            with self.subTest(state=state, blocked=blocked):
                truth = connection_truth(replace(config, **settings), replace(base, **changes), now)
                self.assertEqual((truth.state, truth.paired, truth.reachable, truth.connection["blocked"]),
                                 (state, paired, reachable, blocked))
        fallback = replace(base, selected="home-assistant", direct_paired=False,
                           ha_bound=True, ha_authorized=True, ha_usable=True, ha_health=0)
        truth = connection_truth(replace(config, fallback=True), fallback, now)
        self.assertEqual((truth.paired, truth.connection["direct_paired"], truth.connection["fallback"]), (True, False, True))
        self.assertEqual(truth.connection["reason"], "direct-unavailable")
        wled = connection_truth(AdapterConfig("strip", "wled"), RouteObservation(), now)
        self.assertTrue(wled.connection["direct_paired"])
        self.assertFalse(wled.reachable)

    def test_pairing_deadline_storage_and_shared_owner(self):
        clock = ManualClock()
        saves = []
        def store(owner, material, *, deadline, is_current):
            self.assertTrue(is_current())
            self.assertLess(clock().mono, deadline)
            saves.append(owner)  # never retain/capture credential bytes
            return True
        pairing = MemoryPairing(clock, store)
        def area(light):
            adapter = MemoryAdapter(AdapterConfig(light, "hue", credential_owner="shared-bridge"),
                                    clock=clock, pairing=pairing, authorized=False)
            adapter.refresh("health")
            return adapter
        first, second = area("area-a"), area("area-b")
        self.assertEqual(first.pairing_start().body(), dict(contract_version=3, paired=False))
        clock.advance(29)
        self.assertEqual(second.pairing_start().status, 202)
        clock.advance(1)
        self.assertFalse(pairing.complete("shared-bridge"))
        self.assertEqual(saves, [])  # repeat did not extend FIRST-202 deadline
        first.refresh("health")
        self.assertEqual(first.pairing_start().status, 202)
        self.assertTrue(pairing.complete("shared-bridge"))
        self.assertTrue(second.truth().paired)
        self.assertTrue(second.pairing_status())
        self.assertEqual(second.pairing_start().status, 200)
        self.assertEqual(saves, ["shared-bridge"])
        first.fault(unauthorized=True)
        self.assertFalse(first.pairing_status())

    def test_failed_or_late_storage_never_marks_paired(self):
        for failure in ("raise", "false", "late"):
            with self.subTest(failure=failure):
                clock = ManualClock()
                def store(owner, material, *, deadline, is_current):
                    if failure == "raise":
                        raise RuntimeError("synthetic storage failure")
                    if failure == "late":
                        clock.advance(30)
                    return failure != "false"
                pairing = MemoryPairing(clock, store)
                pairing.start("reference")
                self.assertFalse(pairing.complete("reference"))
                self.assertFalse(pairing.validated("reference"))

    def test_ha_closed_calls_filter_and_effect_intersection(self):
        ha = FakeHACore(("light.reference_a", "light.reference_b"))
        forbidden = [("GET", "/api/states", None), ("POST", "/api/states/light.reference_a", {}),
                     ("POST", "/api/services/script/turn_on", {}), ("POST", "/api/websocket", {"type": "call_service"})]
        for method, path, body in forbidden:
            self.assertRefused("unsupported", lambda: ha.request(method, path, body))
        for data in ({"entity_id": ["all"]}, {"entity_id": []},
                     {"entity_id": ["light.reference_a"], "area_id": "reference"},
                     {"entity_id": ["light.reference_a"], "hs_color": [0, 100], "effect": "Reference"}):
            self.assertRefused("bad-request", lambda: ha.call("turn_on", data))
        received = []
        unsubscribe = ha.subscribe(["light.reference_a"], lambda entity, state: received.append(state))
        ha.emit("light.other", {"state": "off"})
        ha.emit("light.reference_b", {"state": "off", "effect_list": []})
        ha.emit("light.reference_a", {"state": "on", "effect": None, "effect_list": ["Reference"]})
        self.assertEqual(len(received), 1)
        self.assertEqual(ha.effects(), ([], (False, None)))
        unsubscribe()
        self.assertRefused("bad-request", lambda: ha.subscribe(["*"], lambda *args: None))
        ha.call("turn_off", {"entity_id": ["light.reference_a"]})
        self.assertEqual(ha.calls[-1].points, ("entity:0",))
        self.assertNotIn("light.reference_a", repr(ha.calls))
        self.assertEqual(ha.request("GET", "/api/states/light.reference_a")["state"], "on")

    def test_transient_cache_failure_unknown_current_and_clock_jump(self):
        adapter = make_memory_adapter("nanoleaf")
        for surface in ("health", "layout", "effect-list", "current"):
            adapter.refresh(surface)
        digest = adapter.read_layout().revision
        adapter.clock.wall += 100000  # validity uses monotonic observation age
        self.assertEqual(adapter.read_layout().status, "ready")
        adapter.fault(offline=True)
        adapter.refresh("layout")
        self.assertEqual((adapter.read_layout().status, adapter.read_layout().reason,
                          adapter.read_layout().revision), ("stale", "device-unreachable", digest))
        adapter.fault()
        adapter.refresh("health")
        adapter._effects = replace(adapter._effects, unknown_current=True, failed=False)
        effects = adapter.read_effects()
        self.assertEqual((effects.status, effects.reason, effects.current), ("ready", "unknown-current", ()))
        adapter.play_effect(effects.items[0].id, PlaySettings())

    def test_native_effect_does_not_depend_on_layout_and_stop_ignores_caches(self):
        adapter = make_memory_adapter("wled")
        adapter.refresh("health")
        adapter.refresh("effect-list")
        adapter.play_effect(adapter.read_effects().items[0].id, PlaySettings())
        adapter.set_power(False)
        self.assertIsNone(adapter.read_frame()["frame"])
        adapter.fault(external_sync=True)
        self.assertRefused("syncing", lambda: adapter.set_power(False))

    def test_default_sky_ha_and_unverified_direct_gate(self):
        self.assertEqual(make_memory_adapter("lametric-sky").config.mode, "home-assistant")
        direct = make_memory_adapter("lametric-sky", mode="direct")
        direct.refresh("health")
        self.assertRefused("unsupported", lambda: direct.set_power(True))

    def test_passive_read_and_listed_mutation_capture(self):
        adapter = make_memory_adapter("nanoleaf", listed_only=True)
        for surface in ("health", "layout", "effect-list", "current"):
            adapter.refresh(surface)
        before = list(adapter.events)
        for read in (adapter.truth, adapter.observe, adapter.capabilities,
                     adapter.read_layout, adapter.read_effects, adapter.read_frame, adapter.pairing_status):
            read()
        self.assertEqual(adapter.events, before)
        for action in (adapter.pairing_start, lambda: adapter.set_power(False),
                       lambda: adapter.play_effect("invalid", PlaySettings()),
                       lambda: adapter.apply_colours(ColourFrame(0, PlaySettings(), ()))):
            self.assertRefused("listed-only", action)
        self.assertEqual(adapter.events, before)
        self.assertTrue(all(event.operation == "read" for event in adapter.events))

    def test_invalid_frame_never_changes_completed_snapshot_or_capture(self):
        adapter = make_memory_adapter("wled")
        adapter.refresh("health")
        adapter.refresh("layout")
        layout = adapter.read_layout()
        samples = tuple(Sample(point["id"], dict(ct=370)) for point in layout.path["points"])
        frame = ColourFrame(.125, PlaySettings(), samples, layout.revision)
        result = adapter.apply_colours(frame)
        before = list(adapter.events)
        for invalid, word in ((replace(frame, layout_revision="0" * 64), "cache-stale"),
                              (replace(frame, samples=samples[::-1]), "bad-request"),
                              (replace(frame, samples=samples * 901), "bad-request"),
                              (replace(frame, samples=(Sample(samples[0].point, dict(hue=360, sat=100)),)), "bad-request"),
                              (replace(frame, samples=(Sample(samples[0].point, dict(hue=.01, sat=100)),)), "bad-request")):
            self.assertRefused(word, lambda: adapter.apply_colours(invalid))
        self.assertEqual(adapter.read_frame()["frame"], result)
        self.assertEqual(adapter.events, before)
        adapter.clock.advance(900.0001)
        adapter.refresh("health")
        self.assertRefused("cache-stale", lambda: adapter.apply_colours(frame))
        adapter.set_power(False)  # Stop/off remains independent of expired layout

    def test_effect_prefix_safety_and_byte_limits(self):
        for effect in ("wled:00", "wled:65536", "nanoleaf:unknown", "ha:" + "A" * 64):
            self.assertRefused("size-limit", lambda: EffectRef(effect, "Reference"))
        for name in ("\u202eUnsafe", "\ud800", "x" * 97, "\U0001f4a1" * 25, " "):
            self.assertRefused("size-limit", lambda: EffectRef("wled:0", name))
        self.assertEqual(EffectRef("wled:65535", "\U0001f4a1" * 24).id, "wled:65535")
        ha = FakeHACore()
        ha.emit("light.reference_0", dict(state="on", effect=None, effect_list=["x" * 97]))
        adapter = make_memory_adapter("lametric-sky", ha=ha)
        adapter.refresh("health")
        adapter.refresh("effect-list")
        detail = adapter.read_effects()
        self.assertEqual((detail.status, detail.reason, detail.items), ("unavailable", "size-limit", ()))
        self.assertFalse(adapter.capabilities().effects)

    def test_pairing_mode_refusals_and_wled_offline_authorization(self):
        self.assertEqual(make_memory_adapter("wled", authorized=False).pairing_start().status, 200)
        self.assertRefused("not-paired", lambda: make_memory_adapter("pendant", authorized=False).pairing_start())
        self.assertRefused("needs-secret", lambda: make_memory_adapter("lametric-sky", mode="direct", authorized=False).pairing_start())
        self.assertRefused("ha-unbound", lambda: make_memory_adapter("wled", mode="home-assistant", ha_bound=False).pairing_start())
        self.assertRefused("device-unreachable", lambda: make_memory_adapter("hue", mode="home-assistant").pairing_start())


def _config(light, adapter, number, *, listed=False, output=None):
    refs = (DeviceRef("mac", f"02:00:00:00:00:{number:02x}"),)
    if adapter == "pendant":
        refs += (DeviceRef("mac", "02:00:00:00:01:00"),)
    kind = {"pendant": "pendant", "hue": "hue-area", "wled": "wled"}.get(adapter, "effects")
    return LightConfig(AdapterConfig(light, adapter, listed_only=listed, house_enabled=True),
                       "Reference", kind, refs, (output or light,))


def _playback(light, pendant):
    value = dict(running=False, started_at=None, ends_at=None, last_end=None,
                 settings=dict(light=light, program="rainbow", round=48, brightness=80, offset=0,
                               duration=120, end="default", transition=100, plays="loop", direction="forward"),
                 now=dict(phase=0, interval=None, sent=None), favourites=[
                     dict(id=str(i), name="Reference", colour=dict(ct=370)) for i in range(1, 7)], chosen="4")
    value.update(dict(lamps=dict(up="unknown", down="unknown"), mqtt="disconnected") if pendant else dict(playing=None))
    return value


class RegistryTests(ErrorAssertions, unittest.TestCase):
    def test_exact_status_keys_order_and_listed_policy(self):
        registry = LightRegistry((_config("strip", "wled", 2, listed=True),
                                  _config("pendant", "pendant", 1)), MemoryAdapter)
        playbacks = {"pendant": _playback("pendant", True), "strip": _playback("strip", False)}
        entries = registry.status_entries(playbacks, at=Moment(1000, 0))
        self.assertEqual([entry["id"] for entry in entries], ["pendant", "strip"])
        expected = {"id", "name", "kind", "adapter", "mode", "devices", "paired", "reachable", "state",
                    "house_enabled", "connection", "capabilities", "layout", "effects", "playback"}
        self.assertTrue(all(set(entry) == expected for entry in entries))
        self.assertFalse(entries[1]["house_enabled"])
        self.assertRefused("listed-only", lambda: registry.require_control("strip"))
        self.assertRefused("bad-request", lambda: registry.get("unknown"))
        entries[0]["playback"]["settings"]["round"] = 10
        self.assertEqual(playbacks["pendant"]["settings"]["round"], 48)
        playbacks["strip"]["settings"]["light"] = "pendant"
        self.assertRefused("bad-request", lambda: registry.status_entries(playbacks, at=Moment(1000, 0)))

    def test_status_uses_one_captured_time_for_all_projections(self):
        clock = ManualClock()
        registry = LightRegistry((_config("pendant", "pendant", 1), _config("area", "hue", 2)),
                                 lambda config: MemoryAdapter(config, clock=clock))
        playbacks = {"pendant": _playback("pendant", True), "area": _playback("area", False)}
        for light in registry:
            light.adapter.refresh("layout")
            light.adapter.refresh("health")
        captured = clock()
        clock.advance(901)
        entries = registry.status_entries(playbacks, at=captured)
        self.assertEqual(entries[1]["state"], "ready")
        self.assertEqual(entries[1]["layout"]["status"], "ready")
        self.assertTrue(entries[1]["capabilities"]["spatial"])
        current = registry.status_entries(playbacks, at=clock())
        self.assertEqual(current[1]["state"], "offline")
        self.assertEqual(current[1]["layout"]["status"], "stale")

    def test_all_inventory_validated_before_factory_and_ownership_conflicts(self):
        calls = []
        def factory(config):
            calls.append(config.light)
            return MemoryAdapter(config)
        pendant = _config("pendant", "pendant", 1)
        bad = _config("strip", "wled", 2, output="pendant")
        self.assertRefused("bad-request", lambda: LightRegistry((pendant, bad), factory))
        self.assertEqual(calls, [])
        hue_a = _config("area-a", "hue", 3)
        hue_b = _config("area-b", "hue", 3)
        self.assertEqual(len(list(LightRegistry((hue_b, pendant, hue_a), factory))), 3)
        overlap = replace(hue_b, physical_outputs=hue_a.physical_outputs)
        self.assertRefused("bad-request", lambda: LightRegistry((pendant, hue_a, overlap), factory))
        for config in (replace(pendant, devices=pendant.devices[:1]),
                       replace(pendant, name="\u202eUnsafe"),
                       replace(hue_a, devices=(DeviceRef("ieee", "0x0000000000000000"),))):
            self.assertRefused("bad-request", config.validate)


if __name__ == "__main__":
    unittest.main()
