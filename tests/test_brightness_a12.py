"""A12 through the real controller/scheduler and injected protocol peers only."""

from copy import deepcopy
from dataclasses import replace
import json
import math
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import socket

from service import api_v3, farbspiel, v3_runtime
from service.adapters.base import AdapterConfig, DispatchContext, DispatchResult
from service.adapters.memory import ManualClock, MemoryAdapter
from service.adapters.lametric_sky import rgb888
from service.lights import DeviceRef, LightConfig, LightRegistry
from test_api_v3 import fake, request
from test_adapter_nanoleaf import adapter_fixture
from test_adapter_home_assistant import fixture as ha_fixture
from test_adapter_pendant import Fixture as PendantFixture
from test_adapter_lametric_sky import SkyFixture
from fakes.hue_bridge_fake import make_hue
from fakes.wled_fake import WledFake


def call(adapter, name, *args, **kwargs):
    result = getattr(adapter, name)(*args, context=DispatchContext(adapter.clock().mono + 10, lambda: True), **kwargs)
    if result.error:
        raise AssertionError((name, result.error))
    return result


class Harness:
    """Real Runtime.paint/API; transport refresh is deterministic and explicit."""
    def __init__(self, adapter):
        self.adapter, self.clock, self.counter = adapter, adapter.clock, 0
        lid = adapter.config.light
        configs = []
        adapters = {lid: adapter}
        if lid != "pendant":
            config = AdapterConfig("pendant", "pendant", listed_only=True)
            adapters["pendant"] = MemoryAdapter(config, clock=self.clock)
        for key, instance in adapters.items():
            refs = (DeviceRef("mac", "02:00:00:00:00:01" if key == "pendant" else "02:00:00:00:00:03"),)
            if key == "pendant":
                refs += (DeviceRef("mac", "02:00:00:00:00:02"),)
            kind = {"pendant": "pendant", "hue": "hue-area", "wled": "wled"}.get(instance.config.adapter, "effects")
            configs.append(LightConfig(instance.config, "Reference", kind, refs, ("output-" + key,)))
        self.registry = LightRegistry(tuple(configs), lambda c: adapters[c.light])
        self.api = api_v3.APIv3(self.registry, api_v3.MemoryLibrary(
            v3_runtime.factory_catalogue(farbspiel, self.clock().wall)), clock=self.clock)
        self.runtime = object.__new__(v3_runtime.Runtime)
        self.runtime.__dict__.update(api=self.api, registry=self.registry, clock=self.clock,
            producer=farbspiel, closing=False, engine={}, next_frame={}, owned_generations={},
            config=SimpleNamespace(lights=[SimpleNamespace(public=SimpleNamespace(adapter=adapter.config),
                ha_binding=getattr(getattr(adapter, "client", None), "binding", None))]))
        self.runtime.process_events = lambda: None
        self.runtime._correct_pendant_foreign = lambda *args: None

    def post(self, path, **values):
        self.counter += 1
        return self.api.handle(request(path, dict(contract_version=3, light=self.adapter.config.light, **values),
                                       counter=self.counter))

    def ok(self, path, **values):
        code, body = self.post(path, **values)
        assert code == 200, (path, code, body)
        return body

    def paint(self):
        self.runtime.paint(self.adapter.config.light)

    @property
    def playback(self):
        return self.api.playbacks[self.adapter.config.light]


class BrightnessA12(SkyFixture, unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(socket.socket, "connect", side_effect=AssertionError("real socket")))

    def adapters(self):
        clock = ManualClock()
        pendant = PendantFixture(self, clock, recovery_profile=False).ready()
        yield "pendant", pendant.adapter, pendant
        nano, wire, clock = adapter_fixture(orientation_confirmed=True)
        for surface in ("health", "layout", "effect-list", "current"):
            call(nano, "refresh", surface)
        yield "nanoleaf", nano, wire
        hue, wire, bridge = make_hue()
        for surface in ("health", "layout", "current"):
            call(hue, "refresh", surface)
        yield "hue", hue, wire
        clock = ManualClock()
        wire = WledFake(clock=clock)
        wled = wire.adapter()
        wled.transport._wait = clock.advance
        for surface in ("health", "layout", "effect-list", "current"):
            call(wled, "refresh", surface)
        yield "wled", wled, wire
        sky = self.ready()
        yield "sky", sky, self.fake
        for kind in ("pendant", "hue", "nanoleaf", "lametric-sky", "wled"):
            ha, client, wire, clock = ha_fixture(adapter=kind)
            for surface in ("health", "effect-list", "current"):
                call(ha, "refresh", surface)
            yield "ha-" + kind, ha, wire

    def harness(self, adapter):
        if callable(getattr(adapter, "close", None)):
            self.addCleanup(adapter.close)
        harness = Harness(adapter)
        self.addCleanup(harness.api.close)
        return harness

    def test_default_look_30_and_100_on_every_active_route(self):
        for family, adapter, wire in self.adapters():
            with self.subTest(family=family):
                h = self.harness(adapter)
                for percent in (30, 100):
                    h.ok("/api/settings", brightness=percent)
                    h.clock.advance(1.1)  # admit under the real shared HTTP rate budget
                    h.ok("/api/stop", look="default")
                    self.assertFalse(h.playback["running"])
                    if family == "pendant":
                        payloads = [c[1] for c in wire.client.calls if c[0].endswith("/set")][-2:]
                        self.assertEqual([p["brightness"] for p in payloads], [round(percent * 254 / 100)] * 2)
                        self.assertEqual([p["color_temp"] for p in payloads], [370, 370])
                    elif family == "nanoleaf":
                        self.assertEqual(wire.state["brightness"]["value"], percent)
                    elif family == "wled":
                        self.assertEqual(wire.state["bri"], round(percent * 255 / 100))
                    elif family == "hue":
                        self.assertEqual([v["dimming"]["brightness"] for v in wire.resources["light"]], [percent] * 3)
                    elif family == "sky":
                        self.assertEqual(wire.display["brightness"], 67)
                        self.assertEqual(wire.display["brightness_mode"], "manual")
                        self.assertEqual(wire.packets[-1][1][-3:], rgb888({"ct": 370}, percent))
                    else:
                        self.assertTrue(wire.calls)
                        self.assertEqual(wire.calls[-1].fields["brightness_pct"], percent)

    def test_next_scene_frame_uses_new_brightness_without_start_or_phase_reset(self):
        for family, adapter, wire in self.adapters():
            with self.subTest(family=family):
                h = self.harness(adapter)
                h.ok("/api/settings", brightness=30, duration=5, transition=50)
                h.ok("/api/start")
                h.paint()
                p = h.playback
                self.assertTrue(p["running"])
                self.assertEqual(p["now"]["sent"]["brightness"], 30)
                origin = h.api.phase_at[adapter.config.light]
                times = (p["started_at"], p["ends_at"])
                generation = h.api.generations[adapter.config.light]
                adapter_generation = adapter.snapshot().generation
                due = h.runtime.next_frame[adapter.config.light]
                self.assertTrue(math.isfinite(due))
                h.clock.advance(.25)
                phase = h.api.phase(adapter.config.light, h.clock())
                before = deepcopy(p["now"]["sent"])
                h.ok("/api/settings", brightness=100)
                self.assertEqual(h.api.phase(adapter.config.light, h.clock()), phase)
                self.assertEqual(h.api.phase_at[adapter.config.light], origin)
                self.assertEqual((p["started_at"], p["ends_at"]), times)
                self.assertEqual(h.api.generations[adapter.config.light], generation)
                self.assertEqual(p["now"]["sent"], before)
                h.paint()
                self.assertEqual(h.runtime.next_frame[adapter.config.light], due)
                self.assertEqual(p["now"]["sent"], before)
                h.clock.advance(max(0, due - h.clock().mono))
                h.paint()
                self.assertTrue(p["running"])
                self.assertEqual(p["now"]["sent"]["brightness"], 100)
                self.assertEqual(adapter.snapshot().generation, adapter_generation)
                self.assertEqual(h.api.phase_at[adapter.config.light], origin)
                self.assertEqual((p["started_at"], p["ends_at"]), times)
                if family == "pendant":
                    payloads = [c[1] for c in wire.client.calls if c[0].endswith("/set")][-2:]
                    self.assertEqual([p["brightness"] for p in payloads], [254, 254])
                elif family == "nanoleaf":
                    self.assertEqual(wire.state["brightness"]["value"], 100)
                elif family == "wled":
                    self.assertEqual(wire.state["bri"], 255)
                elif family == "hue":
                    self.assertEqual(wire.frames[-1].brightness, 100)
                elif family.startswith("ha-"):
                    self.assertEqual(wire.calls[-1].fields["brightness_pct"], 100)

    def test_native_effect_brightness_write_does_not_reselect_effect(self):
        for family, adapter, wire in self.adapters():
            with self.subTest(family=family):
                h = self.harness(adapter)
                effects = adapter.read_effects().items
                if not adapter.capabilities().effects:
                    self.assertFalse(effects)
                    continue
                h.ok("/api/settings", brightness=30, duration=5)
                h.ok("/api/effects/play", effect=effects[0].id)
                p = h.playback
                before = deepcopy(p)
                generation = adapter.snapshot().generation
                if family.startswith("ha-"):
                    count = len(wire.calls)
                elif family == "nanoleaf":
                    count = len(wire.commands)
                elif family == "wled":
                    count = len(wire.requests)
                h.ok("/api/settings", brightness=100)
                self.assertTrue(p["running"])
                self.assertEqual((p["started_at"], p["ends_at"], p["now"]["phase"]),
                                 (before["started_at"], before["ends_at"], before["now"]["phase"]))
                self.assertEqual(p["now"]["sent"]["effect"], before["now"]["sent"]["effect"])
                self.assertEqual(p["now"]["sent"]["brightness"], 100)
                self.assertEqual(adapter.snapshot().generation, generation)
                if family.startswith("ha-"):
                    self.assertEqual(len(wire.calls[count:]), 1)
                    self.assertEqual(wire.calls[-1].fields, {"brightness_pct": 100})
                elif family == "nanoleaf":
                    self.assertEqual(wire.state["brightness"]["value"], 100)
                    self.assertTrue(all(c.operation != "effect" for c in wire.commands[count:]))
                elif family == "wled":
                    writes = [r for r in wire.requests[count:] if r[1] == "POST"]
                    self.assertEqual(len(writes), 1)
                    self.assertNotIn("fx", json.dumps(writes))
                    self.assertEqual(wire.state["bri"], 255)

    def test_ha_onoff_only_reports_false_and_refuses_atomically(self):
        ha, client, wire, clock = ha_fixture()
        self.addCleanup(ha.close)
        wire._states["light.reference_0"]["attributes"].update(supported_color_modes=["onoff"], supported_features=0)
        call(ha, "refresh", "health")
        h = self.harness(ha)
        self.assertFalse(ha.capabilities().brightness)
        before = deepcopy(h.playback)
        self.assertEqual(h.post("/api/settings", brightness=30), (400, {"error": "unsupported"}))
        self.assertEqual(h.playback, before)
        self.assertEqual(wire.calls, [])
        # The existing default look still refuses an unsupported chosen colour.
        self.assertEqual(h.post("/api/stop", look="default"), (400, {"error": "unsupported"}))
        self.assertEqual(wire.calls, [])

    def test_ha_requires_advertised_brightness_pct_service_field(self):
        for kind in ("pendant", "hue", "nanoleaf", "lametric-sky", "wled"):
            with self.subTest(kind=kind):
                ha, client, wire, clock = ha_fixture(adapter=kind)
                wire.services[0]["services"]["turn_on"]["fields"].pop("brightness_pct")
                call(ha, "refresh", "health")
                h = self.harness(ha)
                self.assertTrue(ha.capabilities().on_off)
                self.assertFalse(ha.capabilities().brightness)
                self.assertEqual(h.post("/api/settings", brightness=30), (400, {"error": "unsupported"}))
                self.assertEqual(wire.calls, [])

    def test_pendant_brightness_refusal_includes_v2_shaped_settings(self):
        direct = PendantFixture(self, ManualClock(), recovery_profile=False).adapter
        ha, client, wire, clock = ha_fixture(adapter="pendant", reviewed=False)
        for adapter in (direct, ha):
            with self.subTest(route=adapter.config.mode):
                h = self.harness(adapter)
                before = deepcopy(h.playback)
                self.assertFalse(adapter.capabilities().brightness)
                self.assertEqual(h.api.handle(request("/api/settings", dict(brightness=30), counter=None)),
                                 (400, {"error": "unsupported"}))
                self.assertEqual(h.post("/api/settings", brightness=30), (400, {"error": "unsupported"}))
                self.assertEqual(h.playback, before)

    def test_mapped_native_effect_keeps_scene_receipt_and_timer(self):
        for family, adapter, wire in self.adapters():
            if not adapter.capabilities().effects or adapter.config.light == "pendant":
                continue
            with self.subTest(family=family):
                h = self.harness(adapter)
                effect = adapter.read_effects().items[0].id
                h.ok("/api/scenes/target", id="rainbow", target=dict(source="effect", effect=effect))
                h.ok("/api/settings", brightness=30, duration=5)
                h.ok("/api/start")
                before = deepcopy(h.playback)
                self.assertEqual(before["now"]["sent"]["program"], "rainbow")
                h.ok("/api/settings", brightness=100)
                self.assertTrue(h.playback["running"])
                sent = h.playback["now"]["sent"]
                self.assertEqual(sent["brightness"], 100)
                self.assertEqual(sent["program"], "rainbow")
                self.assertEqual(sent["effect"]["id"], effect)
                self.assertEqual(h.playback["ends_at"], before["ends_at"])
                self.assertEqual(h.playback["started_at"], before["started_at"])
                self.assertEqual(adapter.read_frame()["frame"]["sent"], sent)

    def test_house_brightness_preserves_membership_and_next_batch(self):
        fixture = PendantFixture(self, ManualClock(), recovery_profile=False).ready()
        h = self.harness(fixture.adapter)
        api = h.api
        h.ok("/api/lights/participation", enabled=True)
        code, result = api.handle(request("/api/house/start", dict(contract_version=3, program="rainbow")))
        self.assertEqual(code, 200)
        h.paint()
        before = deepcopy(api.house.status())
        origin = api.phase_at["pendant"]
        generation = api.generations["pendant"]
        p = api.playbacks["pendant"]
        code, _ = api.handle(request("/api/settings", dict(contract_version=3, brightness=30), counter=2))
        self.assertEqual(code, 200)
        self.assertEqual(api.house.status(), before)
        self.assertEqual(api.generations["pendant"], generation)
        self.assertEqual(api.phase_at["pendant"], origin)
        h.clock.advance(max(0, h.runtime.next_frame["pendant"] - h.clock().mono))
        h.paint()
        self.assertEqual(p["now"]["sent"]["brightness"], 30)
        self.assertEqual(api.house.status(), before)

    def test_fake_capability_matrix(self):
        runtime = fake.Runtime()
        self.addCleanup(runtime.close)
        api = runtime.api
        status = api.status()
        for row in status["lights"]:
            self.assertIs(type(row["capabilities"]["brightness"]), bool)
            expected = row["id"] not in ("panels-listed", "strip-listed", "sky")
            self.assertEqual(row["capabilities"]["brightness"], expected, row["id"])
            if not expected and row["state"] != "listed-only":
                self.assertEqual(api.handle(request("/api/settings", dict(contract_version=3,
                    light=row["id"], brightness=30), counter=None)), (400, {"error": "unsupported"}))
        adapter = runtime.registry.get("area").adapter
        adapter.fault(unauthorized=True)
        call(adapter, "refresh", "health")
        self.assertFalse(adapter.capabilities().brightness)
        h = self.harness(adapter)
        self.assertEqual(h.post("/api/settings", brightness=30), (400, {"error": "unsupported"}))

    def test_unsupported_and_unpaired_hue_have_no_brightness_write(self):
        hue, wire, bridge = make_hue(authorized=False)
        inert = v3_runtime.InertAdapter(AdapterConfig("unsupported", "nanoleaf"), clock=ManualClock())
        for adapter in (hue, inert):
            with self.subTest(adapter=type(adapter).__name__):
                h = self.harness(adapter)
                self.assertFalse(adapter.capabilities().brightness)
                before = deepcopy(h.playback)
                self.assertEqual(h.post("/api/settings", brightness=30), (400, {"error": "unsupported"}))
                self.assertEqual(h.playback, before)
        self.assertEqual(wire.commands, [])

    def test_fake_colour_frame_keeps_explicit_restart_semantics(self):
        runtime = fake.Runtime()
        self.addCleanup(runtime.close)
        for lid in ("pendant", "area", "panels", "strip"):
            with self.subTest(light=lid):
                runtime.colour_fixture(lid)
                p = runtime.api.playbacks[lid]
                before = deepcopy(p)
                generation = runtime.api.generations[lid]
                phase_at = runtime.api.phase_at[lid]
                code, _ = runtime.api.handle(request("/api/settings", dict(contract_version=3,
                    light=lid, brightness=30), counter=None))
                self.assertEqual(code, 200)
                self.assertEqual(p["now"]["sent"], before["now"]["sent"])
                runtime.clock.advance(.25)
                adapter = runtime.registry.get(lid).adapter
                with patch.object(adapter, "apply_colours", wraps=adapter.apply_colours) as apply:
                    runtime.colour_fixture(lid)
                    self.assertEqual(apply.call_args.args[0].phase, 0)
                p = runtime.api.playbacks[lid]
                self.assertEqual(p["now"]["sent"]["brightness"], 30)
                self.assertGreater(p["started_at"], before["started_at"])
                self.assertGreater(runtime.api.phase_at[lid], phase_at)
                self.assertGreater(runtime.api.generations[lid], generation)
                self.assertFalse(runtime.api.house._owned(lid))

    def test_still_scene_brightness_schedules_one_new_batch(self):
        adapter, wire, clock = adapter_fixture(orientation_confirmed=True)
        for surface in ("health", "layout", "effect-list", "current"):
            call(adapter, "refresh", surface)
        h = self.harness(adapter)
        still = next(p["id"] for p in h.api.factory if p["kind"] == "still")
        h.ok("/api/settings", program=still, brightness=30, duration=5)
        h.ok("/api/start")
        h.paint()
        self.assertTrue(math.isinf(h.runtime.next_frame[adapter.config.light]))
        before = (h.playback["started_at"], h.playback["ends_at"], h.api.phase_at[adapter.config.light])
        h.ok("/api/settings", brightness=100)
        h.paint()
        self.assertEqual(wire.state["brightness"]["value"], 100)
        self.assertEqual((h.playback["started_at"], h.playback["ends_at"], h.api.phase_at[adapter.config.light]), before)

    def test_fake_live_effect(self):
        runtime = fake.Runtime()
        self.addCleanup(runtime.close)
        ha = runtime.registry.get("strip").adapter
        ha.configure_connection(mode="home-assistant", fallback=False)
        for surface in ("health", "effect-list", "current"):
            call(ha, "refresh", surface)
        h = self.harness(ha)
        effect = ha.read_effects().items[0].id
        h.ok("/api/settings", brightness=30)
        h.ok("/api/effects/play", effect=effect)
        h.ok("/api/settings", brightness=100)
        self.assertEqual(h.playback["now"]["sent"]["brightness"], 100)
        self.assertNotIn("effect", ha.ha.calls[-1].fields)
        ha.ha.brightness_supported = False
        self.assertFalse(ha.capabilities().brightness)
        self.assertEqual(h.post("/api/settings", brightness=30), (400, {"error": "unsupported"}))

    def test_sky_default_scales_pixels_leaving_display_and_a8_baseline_intact(self):
        adapter = self.make_adapter(ManualClock())
        self.fake.display["brightness_limit"] = dict(min=5, max=80)
        call(adapter, "refresh", "health")
        call(adapter, "refresh", "layout")
        h = self.harness(adapter)
        for percent in (30, 100, 1):
            h.ok("/api/settings", brightness=percent)
            h.clock.advance(1.1)
            h.ok("/api/stop", look="default")
            self.assertEqual(self.fake.display["brightness"], 67)
            self.assertEqual(self.fake.packets[-1][1][-3:], rgb888({"ct": 370}, percent))
            self.assertIsNone(adapter._state.data["saved"])
        h.clock.advance(5)
        h.ok("/api/stop", look="off")
        baseline = dict(brightness=67, brightness_mode="manual")
        self.assertEqual(adapter._state.data["saved"], baseline)
        h.clock.advance(5)
        h.ok("/api/settings", brightness=30)
        h.ok("/api/stop", look="default")
        self.assertEqual(self.fake.display["brightness"], baseline["brightness"])
        self.assertEqual(self.fake.packets[-1][1][-3:], rgb888({"ct": 370}, 30))
        h.ok("/api/settings", brightness=100)
        h.clock.advance(1.1)
        h.ok("/api/start")
        h.paint()
        self.assertEqual(self.fake.display["brightness"], 67)
        self.assertEqual(h.playback["now"]["sent"]["brightness"], 100)
        samples = {s["point"]: s["colour"] for s in adapter.read_frame()["frame"]["samples"]}
        self.assertEqual(self.fake.packets[-1][1][-3:], rgb888(
            samples["pixel:1:1"], 100))
        self.assertIsNone(adapter._state.data["saved"])

    def test_sky_light_on_retains_base_request_counts(self):
        adapter = self.ready()
        h = self.harness(adapter)
        h.ok("/api/settings", brightness=30)
        before = len(self.fake.commands)
        h.ok("/api/stop", look="default")
        self.assertEqual([c.operation for c in self.fake.commands[before:]], ["write-start"])
        for percent in (100, 1):
            h.clock.advance(1.1)
            h.ok("/api/settings", brightness=percent)
            before = len(self.fake.commands)
            h.ok("/api/stop", look="default")
            self.assertEqual(self.fake.commands[before:], [])
        h.clock.advance(5)
        h.ok("/api/stop", look="off")
        h.clock.advance(5)
        before = len(self.fake.commands)
        h.ok("/api/stop", look="default")
        self.assertEqual([c.operation for c in self.fake.commands[before:]],
                         ["write-display", "read-display", "write-start"])

    def test_fake_sky_pixel_gain_preserves_display_baseline(self):
        runtime = fake.Runtime()
        self.addCleanup(runtime.close)
        self.assertEqual(runtime.handle(request("/__fake/control",
            dict(action="fault", light="sky", kind="owner-key-provisioned")))[0], 200)
        adapter = runtime.registry.get("sky").adapter
        adapter._sky_display.update(brightness=67, brightness_mode="manual")
        baseline = deepcopy(adapter._sky_display)
        h = self.harness(adapter)
        h.ok("/api/settings", brightness=30)
        h.ok("/api/stop", look="default")
        self.assertEqual(adapter._actual_state["pixel_brightness"], 30)
        self.assertEqual(adapter._sky_display, baseline)
        self.assertIsNone(adapter._sky_restore)
        h.ok("/api/stop", look="off")
        self.assertEqual(adapter._sky_restore, baseline)
        h.ok("/api/stop", look="default")
        self.assertEqual(adapter._sky_display, baseline)
        self.assertEqual(adapter._actual_state["brightness"], 67)
        self.assertEqual(adapter._actual_state["pixel_brightness"], 30)
        h.ok("/api/settings", brightness=100)
        h.ok("/api/start")
        h.paint()
        self.assertEqual(adapter._sky_display, baseline)
        self.assertEqual(adapter._actual_state["pixel_brightness"], 100)
        self.assertIsNone(adapter._sky_restore)

    def test_sky_default_restore_preflights_complete_request_budget(self):
        adapter = self.ready()
        call(adapter, "set_power", False)
        before = len(self.fake.commands)
        saved = deepcopy(adapter._state.data["saved"])
        result = adapter.set_power(True, brightness_percent=30,
            context=DispatchContext(adapter.clock().mono + 1.5, lambda: True))
        self.assertEqual(result.error, "deadline-exceeded")
        self.assertEqual(len(self.fake.commands), before)
        self.assertEqual(adapter._state.data["saved"], saved)

    def test_mapped_effect_non_brightness_edits_requeue_scene(self):
        for family, adapter, wire in self.adapters():
            if not adapter.capabilities().effects or adapter.config.light == "pendant":
                continue
            with self.subTest(family=family):
                h = self.harness(adapter)
                effect = adapter.read_effects().items[0].id
                h.ok("/api/scenes/target", id="rainbow", target=dict(source="effect", effect=effect))
                h.ok("/api/start")
                for edit in (dict(offset=90), dict(duration=5), dict(brightness=30, round=60)):
                    with self.subTest(edit=edit), patch.object(h.api, "_queue_scene", wraps=h.api._queue_scene) as queue, \
                            patch.object(adapter, "update_brightness", wraps=adapter.update_brightness) as live:
                        h.clock.advance(1.1)
                        call(adapter, "refresh", "health")
                        h.ok("/api/settings", **edit)
                        queue.assert_called_once()
                        live.assert_not_called()
                        self.assertEqual(h.api.intents[adapter.config.light]["recipe"],
                                         {"source": "effect", "effect": effect})

    def assert_brightness_projection(self, api, adapter):
        """Sweep all public states/routes, including incoherent adapter snapshots."""
        truth = adapter.truth()
        caps = adapter.capabilities()
        for state in ("ready", "offline", "syncing", "needs-secret", "listed-only", "unsupported", "unpaired"):
            for active in (None, "direct", "home-assistant"):
                with self.subTest(adapter=adapter.config.adapter, light=adapter.config.light, state=state, active=active):
                    projected = replace(truth, state=state, paired=True,
                        connection=dict(truth.connection, active=active))
                    forbidden = state in ("listed-only", "unsupported", "unpaired") or active is None
                    with patch.object(adapter, "truth", return_value=projected):
                        if forbidden:
                            self.assertFalse(adapter.capabilities().brightness)
                        # Simulate capability/truth snapshots straddling a route
                        # change: the published row must still be coherent.
                        with patch.object(adapter, "capabilities", return_value=replace(caps, brightness=True)):
                            row = next(r for r in api.status()["lights"] if r["id"] == adapter.config.light)
                            self.assertIs(type(row["capabilities"]["brightness"]), bool)
                            self.assertEqual(row["capabilities"]["brightness"], not forbidden)
                            self.assertEqual(list(row["capabilities"]),
                                ["on_off", "colour", "effects", "spatial", "brightness", "pairing", "transport"])

    def test_runtime_every_adapter_state_brightness_invariants(self):
        for family, adapter, wire in self.adapters():
            with self.subTest(family=family):
                h = self.harness(adapter)
                self.assert_brightness_projection(h.api, adapter)

    def test_fake_every_adapter_state_brightness_invariants(self):
        runtime = fake.Runtime()
        self.addCleanup(runtime.close)
        for light in runtime.registry:
            self.assert_brightness_projection(runtime.api, light.adapter)

    def test_superseded_brightness_failure_does_not_replace_a_new_stop(self):
        runtime = fake.Runtime()
        self.addCleanup(runtime.close)
        adapter = runtime.registry.get("strip").adapter
        h = self.harness(adapter)
        effect = adapter.read_effects().items[0].id
        h.ok("/api/effects/play", effect=effect)
        def supersede(*args, **kwargs):
            h.ok("/api/stop", look="off")
            return DispatchResult("not-sent", error="deadline-exceeded")
        with patch.object(adapter, "update_brightness", side_effect=supersede):
            h.ok("/api/settings", brightness=30)
        self.assertFalse(h.playback["running"])
        self.assertEqual(h.playback["last_end"]["look"], "off")
        self.assertEqual(h.playback["last_end"]["reason"], "user")


if __name__ == "__main__":
    unittest.main()
