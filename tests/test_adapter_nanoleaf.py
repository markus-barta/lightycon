"""Nanoleaf protocol, ownership, custody and cache tests; entirely in process."""

from copy import deepcopy
from dataclasses import replace
import math
from pathlib import Path
import threading
import unittest
import weakref

from service.adapters.base import (
    AdapterConfig, AdapterError, ColourFrame, DispatchContext, DispatchResult, MAX_RAW_BYTES, PlaySettings,
    Sample, revision,
)
from service.adapters.memory import ManualClock
from service.adapters.nanoleaf import ControllerLane, NanoleafAdapter, colour_rgb, panel_layout
from fakes.nanoleaf_fake import NanoleafFake, canvas_layout
from test_adapter_interface import AdapterConformance


def _call(adapter, method, *args, received_at=None, **kwargs):
    """Explicit test-controller receipt; production never invents a context."""
    receipt = adapter.clock().mono if received_at is None else received_at
    context = DispatchContext(receipt + 3, lambda: True)
    if method == 'reconcile' and 'epoch' not in kwargs:
        kwargs['epoch'] = adapter.snapshot().quarantine.epoch if adapter.snapshot().quarantine else 1
    if method == 'set_power':
        kwargs.setdefault('stop', True)
    return getattr(adapter, method)(*args, context=context, **kwargs)


class ErrorAssertions:
    def assertRefused(self, word, action):
        try:
            result = action()
        except AdapterError as error:  # pure validators still raise fixed words
            self.assertEqual(error.word, word)
            self.assertEqual(error.body(), {'error': word})
            self.assertEqual(str(error), word)
        else:
            self.assertIsInstance(result, DispatchResult)
            self.assertEqual(result.error, word)
            self.assertIsNone(result.frame)
            self.assertIsNone(result.pairing)


def adapter_fixture(*, clock=None, listed=False, authorized=True, verified=True,
                    irregular=False, zero=True, load=True, store=None, **options):
    clock = clock or ManualClock()
    fake = NanoleafFake(clock, authorized=authorized, irregular=irregular, zero=zero)
    ids = tuple(row["panelId"] for row in fake.layout["layout"]["positionData"])
    adapter = NanoleafAdapter(AdapterConfig("panels", "nanoleaf", listed_only=listed),
                              transport=fake, clock=clock, wait=clock.advance,
                              load_credential=fake.load if load else None, store=store,
                              recovery_store=options.pop('recovery_store', fake.recovery_store),
                              reviewed_panels=ids, verified_canvas=verified, **options)
    return adapter, fake, clock


def warm(adapter):
    for surface in ("health", "layout", "effect-list", "current"):
        _call(adapter, 'refresh', surface)


def frame(adapter, *, settings=None, colour=None):
    layout = adapter.read_layout()
    return ColourFrame(.125, settings or PlaySettings(),
                       tuple(Sample(point["id"], dict(colour or {"hue": 0, "sat": 100}))
                             for point in layout.path["points"]), layout.revision)


class NanoleafConformance(AdapterConformance, unittest.TestCase):
    @staticmethod
    def make_adapter(clock, listed_only):
        # Generic conformance scripts hold observation time at each boundary.
        # Dedicated tests below use one clock for observation and wire pacing.
        wire_clock = ManualClock()
        fake = NanoleafFake(wire_clock)
        class ConformanceLane(ControllerLane):
            """Translate the fixture's two clock coordinates, retaining pacing.

            Each operation's fence shares one absolute wire deadline across
            its barrier/components. Observation time stays fixed for the shared
            mixin's exact freshness boundaries. Production uses one clock.
            """
            def __init__(self):
                super().__init__(wire_clock, wire_clock.advance)
                self.deadlines = weakref.WeakKeyDictionary()

            def call(self, operation, *, deadline, is_current, **kwargs):
                wire_deadline = self.deadlines.setdefault(is_current,
                    wire_clock().mono + max(0, deadline - clock().mono))
                return super().call(operation, deadline=wire_deadline, is_current=is_current, **kwargs)
        lane = ConformanceLane()
        adapter = NanoleafAdapter(AdapterConfig("panels", "nanoleaf", listed_only=listed_only),
                               transport=fake, clock=clock, load_credential=fake.load,
                               recovery_store=fake.recovery_store,
                               lane=lane,
                               reviewed_panels=(11, 12), verified_canvas=True)
        adapter.events = fake.commands
        # Shared conformance's outcome-injection hook models an abstract batch
        # at the dispatch seam. Dedicated suites exercise the real HTTP mapping,
        # pacing, component ordering, drain and journal paths without this hook.
        queued = []
        adapter.queue_dispatch = lambda outcome, components=(): queued.append((outcome, components))
        dispatch = adapter._dispatch
        def scripted(commands, result, *, operation, **kwargs):
            if not queued:
                return dispatch(commands, result, operation=operation, **kwargs)
            outcome, components = queued.pop(0)
            components = components or (() if outcome == 'not-sent' else (outcome,))
            operation['expected'] = len(components)
            for state in components:
                adapter._ordinal += 1
                operation['components'].append((adapter._ordinal, state))
                if state == 'uncertain':
                    operation['kinds'].add('power')
                    adapter._work[adapter._ordinal] = dict(ordinal=adapter._ordinal, kind='power', target={'on': False})
            if outcome == 'uncertain':
                adapter._quarantine(operation)
            raise AdapterError('ambiguous-command' if outcome == 'uncertain' else 'device-unreachable')
        adapter._dispatch = scripted
        return adapter


class LayoutTests(ErrorAssertions, unittest.TestCase):
    def test_shape_enum_orientation_wrap_and_subprecision_size_refusal(self):
        expected = {0: "triangle", 1: "accessory", 2: "square", 3: "square", 4: "square",
                    7: "hexagon", 8: "triangle", 9: "mini-triangle", 12: "accessory",
                    14: "hexagon", 16: "point", 17: "line", 18: "line",
                    19: "accessory", 20: "accessory", 15: "unknown"}
        raw = canvas_layout()
        raw["layout"]["positionData"] = [dict(panelId=i, x=i*100, y=0, o=720, shapeType=shape)
                                          for i, shape in enumerate(expected)]
        raw["layout"]["numPanels"] = len(expected)
        geometry, path, safe = panel_layout(raw["layout"], dict(value=360))
        self.assertEqual([p["shape"] for p in geometry["panels"]], list(expected.values()))
        self.assertTrue(all(p["orientation"] == 0 for p in geometry["panels"]))
        self.assertFalse(safe)
        adapter, fake, clock = adapter_fixture()
        fake.layout["layout"]["sideLength"] = .00001
        warm(adapter)
        self.assertEqual(adapter.read_layout().reason, "invalid-layout")

    def test_exact_emitting_bounds_axes_and_hash(self):
        # Explicit legacy firmware fixture; modern zero-side coverage is below.
        adapter, fake, clock = adapter_fixture(zero=False)
        warm(adapter)
        detail = adapter.read_layout()
        self.assertEqual(detail.geometry, dict(type="nanoleaf", global_orientation=0, panels=[
            dict(id=11, x=0, y=0, orientation=0, side_length=100, side_source="device", shape="square", renderable=True),
            dict(id=12, x=0, y=100, orientation=0, side_length=100, side_source="device", shape="square", renderable=True)]))
        self.assertEqual(detail.path, dict(rule="clockwise-v1", coordinate_space="normalized-device",
                                          aspect=.5, points=[
            dict(id="panel:11", x=.5, y=.25, position=0, placed="device"),
            dict(id="panel:12", x=.5, y=.75, position=.5, placed="device")]))
        self.assertEqual(detail.revision, revision(dict(geometry=detail.geometry, path=detail.path)))
        self.assertTrue(adapter.capabilities().spatial)
        fake.layout["layout"]["positionData"].reverse()
        _call(adapter, 'refresh', 'layout')
        self.assertEqual(adapter.read_layout().revision, detail.revision)

    def test_irregular_rotated_control_squares_and_independent_geometry(self):
        adapter, fake, clock = adapter_fixture(irregular=True, zero=False, orientation_confirmed=True)
        warm(adapter)
        layout = adapter.read_layout()
        self.assertEqual(layout.geometry["global_orientation"], 90)
        self.assertEqual([p["orientation"] for p in layout.geometry["panels"]], [0, 0, 270])
        self.assertEqual([p["side_length"] for p in layout.geometry["panels"]], [100, 100, 100])
        self.assertEqual([p["id"] for p in layout.path["points"]], ["panel:11", "panel:19", "panel:12"])
        # Screen bounds before rotation: [-50,200] x [-50,150].
        # Clockwise 90 degrees swaps those extents: width200 / height250.
        self.assertEqual(layout.path["aspect"], .8)
        self.assertEqual([(p["x"], p["y"], p["position"]) for p in layout.path["points"]],
                         [(.75, .2, .0936), (.25, .8, .5936), (.25, .2, .9064)])
        # Every public number respects the four-place contract.
        def check(value):
            if isinstance(value, float):
                self.assertEqual(value, round(value, 4))
            elif isinstance(value, dict):
                for child in value.values():
                    check(child)
            elif isinstance(value, list):
                for child in value:
                    check(child)
        check(layout.envelope("panels"))

    def test_zero_placeholder_accessory_and_unknown_shape(self):
        adapter, fake, clock = adapter_fixture()
        fake.layout = canvas_layout(zero=True)
        fake.layout["layout"]["positionData"].append(dict(panelId=21, x=500, y=0, o=0, shapeType=12))
        fake.layout["layout"]["numPanels"] = 3
        warm(adapter)
        layout = adapter.read_layout()
        self.assertEqual([p["side_length"] for p in layout.geometry["panels"]], [100, 100, 1])
        self.assertFalse(layout.geometry["panels"][2]["renderable"])
        self.assertEqual(len(layout.path["points"]), 2)
        self.assertEqual(layout.path["aspect"], .5)
        self.assertEqual([p["side_source"] for p in layout.geometry["panels"]], ["nominal", "nominal", "placeholder"])
        fake.layout["layout"]["positionData"][2]["shapeType"] = 65535
        _call(adapter, 'refresh', 'layout')
        self.assertEqual(adapter.read_layout().geometry["panels"][2]["shape"], "unknown")
        self.assertFalse(adapter.capabilities().spatial)
        self.assertRefused("unsupported", lambda: _call(adapter, 'apply_colours', frame(adapter)))
        self.assertEqual(fake.commands, [])

    def test_unknown_only_layout_stays_informational(self):
        adapter, fake, clock = adapter_fixture()
        for row in fake.layout["layout"]["positionData"]:
            row["shapeType"] = 65535
        warm(adapter)
        self.assertEqual(adapter.read_layout().status, "ready")
        self.assertEqual(adapter.read_layout().path["points"], [])
        self.assertFalse(adapter.capabilities().spatial)

    def test_unverified_firmware_and_unreviewed_membership_never_dispatch(self):
        for verified in (False, True):
            adapter, fake, clock = adapter_fixture(verified=verified)
            if verified:
                fake.layout["layout"]["positionData"][1]["panelId"] = 99
            warm(adapter)
            self.assertFalse(adapter.capabilities().spatial)
            self.assertRefused("unsupported", lambda: _call(adapter, 'apply_colours', frame(adapter)))
            self.assertEqual(fake.commands, [])
            # Native effects are independent of spatial fixture acceptance.
            _call(adapter, 'play_effect', adapter.read_effects().items[0].id, PlaySettings())
            self.assertEqual(fake.commands[-1].operation, "effect")

    def test_invalid_and_oversize_layout_no_partial_cache(self):
        for change, reason in (("negative", "invalid-layout"), ("duplicate", "invalid-layout"),
                               ("count", "invalid-layout"), ("nonfinite", "invalid-layout"),
                               ("missing", "invalid-layout"), ("oversize", "size-limit")):
            with self.subTest(change=change):
                adapter, fake, clock = adapter_fixture()
                warm(adapter)
                old = frame(adapter)
                rows = fake.layout["layout"]["positionData"]
                if change == "negative":
                    fake.layout["layout"]["sideLength"] = -1
                elif change == "duplicate":
                    rows[1]["panelId"] = 11
                elif change == "count":
                    fake.layout["layout"]["numPanels"] = 1
                elif change == "nonfinite":
                    rows[0]["x"] = math.inf
                elif change == "missing":
                    rows[0].pop("shapeType")
                else:
                    fake.layout["layout"].update(numPanels=257, positionData=[
                        dict(panelId=i, x=i, y=0, o=0, shapeType=2) for i in range(257)])
                _call(adapter, 'refresh', 'layout')
                detail = adapter.read_layout()
                self.assertEqual((detail.status, detail.reason, detail.observed_at, detail.geometry),
                                 ("unavailable", reason, None, None))
                self.assertRefused("layout-size-limit" if reason == "size-limit" else "cache-stale",
                                   lambda: _call(adapter, 'apply_colours', old))
                self.assertEqual(fake.commands, [])

    def test_layout_change_invalidates_inflight_frame_without_enrollment(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        old = frame(adapter)
        _call(adapter, 'apply_colours', old)
        fake.layout["layout"]["positionData"][1]["x"] = 50
        _call(adapter, 'refresh', 'layout')
        self.assertIsNone(adapter.read_frame()["frame"])
        before = list(fake.commands)
        self.assertRefused("cache-stale", lambda: _call(adapter, 'apply_colours', old))
        self.assertEqual(fake.commands, before)

    def test_transient_failure_preserves_cache_but_revocation_drops_authority(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        digest = adapter.read_layout().revision
        fake.fault = "offline"
        _call(adapter, 'refresh', 'layout')
        self.assertEqual((adapter.read_layout().status, adapter.read_layout().reason,
                          adapter.read_layout().revision), ("stale", "device-unreachable", digest))
        self.assertTrue(adapter.pairing_status())
        fake.fault = "unauthorized"
        _call(adapter, 'refresh', 'health')
        self.assertFalse(adapter.pairing_status())
        self.assertEqual(adapter.read_layout().reason, "not-paired")
        fake.fault = None
        _call(adapter, 'refresh', 'health')
        self.assertFalse(adapter.pairing_status())  # no reload or automatic pairing


class RoundTwoLayoutTests(ErrorAssertions, unittest.TestCase):
    def test_global_clockwise_quarter_turns_keep_panel_orientation_ccw(self):
        raw = canvas_layout(zero=False)["layout"]
        raw["positionData"][0].update(x=100, y=0, o=90)
        raw["positionData"][1].update(x=0, y=0)
        for angle, expected in ((90, {11: (.5, .75), 12: (.5, .25)}),
                                (270, {11: (.5, .25), 12: (.5, .75)})):
            geometry, path, _ = panel_layout(raw, dict(value=angle))
            self.assertEqual(geometry["global_orientation"], angle)
            self.assertEqual(geometry["panels"][0]["orientation"], 270)
            self.assertEqual({int(p["id"][6:]): (p["x"], p["y"]) for p in path["points"]}, expected)

    def test_verified_membership_still_refuses_non_canvas_shapes(self):
        for shape in (0, 7, 8, 9, 14):
            with self.subTest(shape=shape):
                adapter, fake, _ = adapter_fixture(verified=True)
                fake.layout["layout"]["positionData"][1]["shapeType"] = shape
                warm(adapter)
                self.assertEqual(adapter.read_layout().status, "ready")
                self.assertFalse(adapter.capabilities().spatial)
                self.assertFalse(adapter.capabilities().colour)
                self.assertRefused("unsupported", lambda: _call(adapter, 'apply_colours', frame(adapter)))
                self.assertEqual(fake.commands, [])

    def test_colour_capability_matches_available_frame_path(self):
        adapter, fake, clock = adapter_fixture(verified=False)
        warm(adapter)
        self.assertTrue(adapter.capabilities().on_off)
        self.assertFalse(adapter.capabilities().colour)
        self.assertRefused("unsupported", lambda: _call(adapter, 'apply_colours', frame(adapter)))
        adapter, fake, clock = adapter_fixture(verified=True)
        warm(adapter)
        self.assertTrue(adapter.capabilities().colour)
        clock.advance(901)
        self.assertFalse(adapter.capabilities().colour)

    def test_modern_fixture_uses_nominal_and_no_per_panel_side_override(self):
        adapter, fake, _ = adapter_fixture(irregular=True, orientation_confirmed=True)
        rows = fake.layout["layout"]["positionData"]
        self.assertEqual(fake.layout["layout"]["sideLength"], 0)
        self.assertTrue(all(set(row) == {"panelId", "x", "y", "o", "shapeType"} for row in rows))
        warm(adapter)
        original = adapter.read_layout()
        self.assertEqual([p["side_length"] for p in original.geometry["panels"]], [100, 100, 100])
        rows[0]["sideLength"] = 999  # not a vendor field; cannot override parent
        _call(adapter, 'refresh', 'layout')
        self.assertEqual(adapter.read_layout().revision, original.revision)


class OutputTests(ErrorAssertions, unittest.TestCase):
    def test_exact_temporary_bulk_rgb_master_brightness_and_numeric_order(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        result = _call(adapter, 'apply_colours', frame(adapter, settings=PlaySettings(brightness=37))).frame
        bulk = next(command for command in fake.commands if command.points)
        self.assertEqual(bulk.fields, ((11, 255, 0, 0), (12, 255, 0, 0)))
        self.assertEqual(bulk.points, ("panel:11", "panel:12"))
        self.assertEqual(fake.state["brightness"], dict(value=37))
        self.assertEqual(result["sent"]["brightness"], 37)
        self.assertEqual(result["sent"]["confirmation"], "response")
        self.assertEqual(colour_rgb(dict(hue=90, sat=100)), (128, 255, 0))
        self.assertEqual(colour_rgb(dict(hue=270, sat=100)), (128, 0, 255))
        self.assertEqual(colour_rgb(dict(ct=370)), (255, 173, 89))
        self.assertEqual(colour_rgb(dict(ct=153)), (255, 249, 255))
        self.assertEqual(adapter.read_frame()["frame"], result)
        result["samples"].clear()
        self.assertTrue(adapter.read_frame()["frame"]["samples"])

    def test_complete_frame_validation_precedes_all_transport_writes(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        good = frame(adapter)
        saved = _call(adapter, 'apply_colours', good).frame
        calls = list(fake.requests)
        for invalid, word in ((replace(good, samples=good.samples[::-1]), "bad-request"),
                              (replace(good, samples=good.samples[:1]), "bad-request"),
                              (replace(good, samples=good.samples * 901), "bad-request"),
                              (replace(good, layout_revision="0" * 64), "cache-stale"),
                              (replace(good, settings=PlaySettings(brightness=True)), "bad-request"),
                              (replace(good, phase=float("nan")), "bad-request"),
                              (replace(good, samples=(object(),)), "bad-request"),
                              (replace(good, samples=(Sample("panel:11", dict(hue=.01, sat=100)),)), "bad-request")):
            self.assertRefused(word, lambda: _call(adapter, 'apply_colours', invalid))
        self.assertEqual(fake.requests, calls)
        self.assertEqual(adapter.read_frame()["frame"], saved)

    def test_expired_layout_during_rate_wait_blocks_before_first_write(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        good = frame(adapter)
        # Health is refreshed close to layout expiry; only the layout ages out
        # while the reserved wire slot waits. No illumination is allowed.
        clock.advance(adapter._layout.observed.mono + 899.9 - clock().mono)
        _call(adapter, 'refresh', 'health')
        calls = list(fake.commands)
        self.assertRefused("cache-stale", lambda: _call(adapter, 'apply_colours', good))
        self.assertEqual(fake.commands, calls)

    def test_partial_batch_definite_answers_never_quarantine(self):
        for status, word in ((400, "bad-request"), (429, "ambiguous-command"),
                             (503, "ambiguous-command")):
            with self.subTest(status=status):
                adapter, fake, clock = adapter_fixture()
                warm(adapter)
                generation = adapter._generation
                fake.after = lambda *_: setattr(fake, "reply_status", status)
                self.assertRefused(word, lambda: _call(adapter, 'apply_colours', frame(adapter)))
                self.assertEqual(len(fake.commands), 1)
                self.assertIsNone(adapter.read_frame()["frame"])
                self.assertEqual(adapter.observe().ambiguous, status != 400)
                self.assertEqual(adapter._generation, generation + (status != 400))
                self.assertEqual(adapter.dispatch_status().outcome,
                                 "known-partial" if status == 400 else "uncertain")

    def test_sync_and_lease_guards_are_rechecked_after_pacing(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        good = frame(adapter)
        def wait(seconds):
            clock.advance(seconds)
            adapter._obs = replace(adapter._obs, external_sync=True)
        adapter._lane.wait = wait
        self.assertRefused("syncing", lambda: _call(adapter, 'apply_colours', good))
        self.assertEqual(fake.commands, [])
        self.assertRefused("syncing", lambda: _call(adapter, 'set_power', False))

    def test_fake_rejects_persistent_and_malformed_bulk_commands(self):
        fake = NanoleafFake(ManualClock())
        base = dict(write=dict(command="display", animType="static", loop=False, palette=[], colorType="HSB",
                               animData="2 11 1 255 0 0 0 0 12 1 0 0 255 0 0"))
        fake._effect(base)
        for bad in (dict(write=dict(base["write"], command="add")),
                    dict(write=dict(base["write"], command="display/add")),
                    dict(write=dict(base["write"], animData="1 11 1 255 0 0 0 0")),
                    dict(write=dict(base["write"], animData="2 12 1 0 0 0 0 0 11 1 0 0 0 0 0")),
                    dict(write=dict(base["write"], animData="2 11 1 0 0 0 0 1 12 1 0 0 0 0 0")),
                    dict(write=dict(base["write"], name="Saved"))):
            with self.assertRaises(AssertionError):
                fake._effect(bad)

    def test_only_uncertain_writes_quarantine_and_health_reconciles(self):
        for fault in ("timeout-before-write", "timeout-after-write", "cancel-after-first", "cancel-before"):
            with self.subTest(fault=fault):
                adapter, fake, clock = adapter_fixture()
                warm(adapter)
                good = frame(adapter)
                if fault.startswith("timeout"):
                    fake.fault = fault
                elif fault == "cancel-before":
                    fake.before = lambda *_: adapter.invalidate()
                else:
                    fake.after = lambda *_: adapter.invalidate()
                ambiguous = fault == "timeout-after-write"
                word = ("ambiguous-command" if ambiguous else "device-unreachable"
                        if fault == "timeout-before-write" else "deadline-exceeded")
                self.assertRefused(word, lambda: _call(adapter, 'apply_colours', good))
                self.assertIsNone(adapter.read_frame()["frame"])
                self.assertEqual(adapter.observe().ambiguous, ambiguous)
                before = list(fake.commands)
                if ambiguous:
                    self.assertRefused("ambiguous-command", lambda: _call(adapter, 'apply_colours', good))
                    self.assertRefused("ambiguous-command", lambda: _call(adapter, 'set_power', True))
                fake.fault = None
                _call(adapter, 'refresh', 'health')
                if ambiguous:
                    self.assertTrue(adapter.observe().ambiguous)  # bulk pixels remain unobserved
                    adapter._bulk_reconciler = lambda *_a, **_k: good.samples
                    _call(adapter, 'reconcile')
                self.assertFalse(adapter.observe().ambiguous)
                self.assertEqual(adapter._state, (fake.state["on"]["value"], fake.state["brightness"]["value"]))
                self.assertEqual(fake.commands, before)
                self.assertIsNone(adapter.read_frame()["frame"])
                _call(adapter, 'apply_colours', good)  # explicit new intent, no automatic resume

    def test_power_ignores_unrelated_caches_and_obeys_closed_state_surface(self):
        adapter, fake, clock = adapter_fixture()
        _call(adapter, 'refresh', 'health')
        _call(adapter, 'set_power', False)
        self.assertEqual(fake.commands[-1].operation, "off")
        before = list(fake.commands)
        self.assertRefused("unsupported", lambda: _call(adapter, 'set_power', True, colour=dict(ct=370)))
        self.assertEqual(fake.commands, before)
        _call(adapter, 'set_power', True)
        self.assertEqual(fake.state["brightness"], dict(value=79, duration=2))
        self.assertEqual(fake.state.keys(), {"on", "brightness", "colorMode", "hue", "sat", "ct"})
        self.assertIsNone(adapter.read_frame()["frame"])

    def test_listed_only_two_independent_controllers_zero_mutations(self):
        active, first, clock = adapter_fixture()
        listed, second, _ = adapter_fixture(clock=clock, listed=True, store=lambda *_a, **_k: True)
        warm(active)
        warm(listed)
        _call(active, 'apply_colours', frame(active))
        before = list(second.requests)
        for action in (listed.pairing_start, lambda: _call(listed, 'set_power', False), lambda: _call(listed, 'set_power', True),
                       lambda: _call(listed, 'apply_colours', frame(listed)),
                       lambda: _call(listed, 'play_effect', listed.read_effects().items[0].id, PlaySettings())):
            self.assertRefused("listed-only", action)
        listed.pairing_tick()
        self.assertEqual(second.requests, before)
        self.assertEqual((second.commands, second.auth_requests), ([], 0))
        self.assertTrue(first.commands)
        blocked, fake, _ = adapter_fixture(listed=True, passive_allowed=False)
        warm(blocked)
        self.assertEqual(fake.requests, [])
        self.assertEqual(blocked.read_layout().reason, "listed-only")
        self.assertEqual(blocked.read_effects().reason, "listed-only")


class RoundTwoOutputTests(ErrorAssertions, unittest.TestCase):
    def test_cancel_during_final_bulk_never_publishes(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        good = frame(adapter, settings=PlaySettings(brightness=100))
        fake.after = lambda *_: adapter.invalidate()
        self.assertRefused("deadline-exceeded", lambda: _call(adapter, 'apply_colours', good))
        self.assertEqual(len(fake.commands), 1)
        self.assertTrue(fake.commands[0].points)  # cancellation during LAST command
        self.assertIsNone(adapter.read_frame()["frame"])
        self.assertFalse(adapter.observe().ambiguous)  # definitive 204

    def test_request_itself_rejects_post_reply_cancellation(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        current = adapter._fence()
        fake.after = lambda *_: adapter.invalidate()
        self.assertRefused("deadline-exceeded", lambda: adapter._request(
            "PUT", "/state", body=dict(on=dict(value=False)),
            credential=adapter._credential, deadline=clock().mono + 3, current=current))
        self.assertFalse(adapter.observe().ambiguous)

    def test_off_refuses_quarantine_until_ordered_reconciliation_even_after_health_expiry(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        fake.fault = "timeout-after-write"
        self.assertRefused("ambiguous-command", lambda: _call(adapter, 'set_power', False))
        fake.fault = None
        clock.advance(31)
        before = list(fake.commands)
        self.assertRefused("ambiguous-command", lambda: _call(adapter, 'set_power', False))
        self.assertEqual(fake.commands, before)
        _call(adapter, 'refresh', 'health')
        self.assertTrue(adapter.observe().ambiguous)
        _call(adapter, 'reconcile')
        self.assertFalse(adapter.observe().ambiguous)
        self.assertFalse(fake.state["on"]["value"])
        self.assertFalse(adapter._state[0])
        self.assertIsNone(adapter.read_frame()["frame"])

    def test_failed_or_non_state_observation_does_not_clear_quarantine(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        fake.fault = "timeout-after-write"
        self.assertRefused("ambiguous-command", lambda: _call(adapter, 'apply_colours', frame(adapter)))
        fake.fault = None
        _call(adapter, 'refresh', 'layout')
        _call(adapter, 'refresh', 'current')
        self.assertTrue(adapter.observe().ambiguous)
        fake.raw_reply = b'{"on":{"value":true}}'
        _call(adapter, 'refresh', 'health')
        self.assertTrue(adapter.observe().ambiguous)
        fake.raw_reply = None
        _call(adapter, 'refresh', 'health')
        self.assertTrue(adapter.observe().ambiguous)  # state/current are not per-panel evidence

    def test_power_native_minimum_integer_fade_and_no_colour_writes(self):
        adapter, fake, clock = adapter_fixture(verified=False)
        warm(adapter)
        for colour in (dict(ct=370), dict(hue=270, sat=100)):
            before = list(fake.commands)
            self.assertRefused("unsupported", lambda: _call(adapter, 'set_power', True, brightness=1, transition=1.5, colour=colour))
            self.assertEqual(fake.commands, before)
            _call(adapter, 'set_power', True, brightness=1, transition=1.5)
            fields = dict(fake.commands[-1].fields)
            self.assertEqual(set(fields), {"on", "brightness"})
            self.assertEqual(dict(fields["brightness"]), dict(value=1, duration=2))
            self.assertIs(type(fake.state["brightness"]["duration"]), int)

    def test_stable_frames_free_poll_capacity_and_install_before_on(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        _call(adapter, 'set_power', False)
        before = len(fake.requests)
        good = frame(adapter)
        _call(adapter, 'apply_colours', good, intent_on=True)
        self.assertEqual([r[:2] for r in fake.requests[before:]],
                         [("PUT", "/effects"), ("PUT", "/state")])
        before = len(fake.requests)
        for _ in range(3):
            _call(adapter, 'apply_colours', good)
            _call(adapter, 'refresh', 'health')
        calls = fake.requests[before:]
        self.assertEqual([r[:2] for r in calls], [("PUT", "/effects"), ("GET", "/state")] * 3)
        bulk_times = [at for method, resource, at in calls if method == "PUT"]
        self.assertEqual([b - a for a, b in zip(bulk_times, bulk_times[1:])], [1, 1])
        changed = replace(good, settings=PlaySettings(brightness=23))
        _call(adapter, 'apply_colours', changed)
        self.assertEqual(fake.state["brightness"]["value"], 23)

    def test_confirmed_off_cannot_leave_cached_on_for_next_frame(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        good = frame(adapter, settings=PlaySettings(brightness=100))
        _call(adapter, 'apply_colours', good)
        _call(adapter, 'set_power', False)
        _call(adapter, 'apply_colours', good, intent_on=True)  # explicit new Start, not a queued old frame
        self.assertTrue(fake.state["on"]["value"])
        self.assertEqual(fake.commands[-1].points, ())
        self.assertEqual(dict(dict(fake.commands[-1].fields)["on"]), dict(value=True))

    def test_request_budget_starts_before_frame_preparation(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        good = frame(adapter)
        publish = adapter._publish
        def delayed(*args, **kwargs):
            result = publish(*args, **kwargs)
            clock.advance(3)
            return result
        adapter._publish = delayed
        self.assertRefused("deadline-exceeded", lambda: _call(adapter, 'apply_colours', good))
        self.assertEqual(fake.commands, [])


class EffectsTests(ErrorAssertions, unittest.TestCase):
    def test_unsafe_unlisted_current_preserves_playable_catalogue(self):
        for selector in ("x" * 97, "\u202eUnsafe", "\n", {"unexpected": True}):
            for surface in ("current", "effect-list"):
                with self.subTest(selector=selector, surface=surface):
                    adapter, fake, clock = adapter_fixture()
                    warm(adapter)
                    items = adapter.read_effects().items
                    fake.current = selector
                    _call(adapter, 'refresh', surface)
                    detail = adapter.read_effects()
                    self.assertEqual((detail.status, detail.reason, detail.current),
                                     ("ready", "unknown-current", ()))
                    self.assertEqual(detail.items, items)
                    self.assertTrue(adapter.capabilities().effects)
                    _call(adapter, 'play_effect', items[0].id, PlaySettings())
    def test_ids_exact_selectors_unknown_unlisted_and_known_none_current(self):
        adapter, fake, clock = adapter_fixture()
        fake.effects = ["Case", "case", "Same ", "Same"]
        warm(adapter)
        effects = adapter.read_effects()
        self.assertEqual([item.id for item in effects.items], sorted(item.id for item in effects.items))
        expected = "nanoleaf:" + revision(["nanoleaf", "Same "])
        _call(adapter, 'play_effect', expected, PlaySettings(brightness=23))
        self.assertEqual(fake.commands[-1].fields, ("Same ",))
        for current, reason, count in (("Unlisted", None, 1), ("*Solid*", None, 1),
                                       ("*Static*", None, 1), (None, "unknown-current", 0),
                                       ("*Unknown*", "unknown-current", 0),
                                       ("*Dynamic*", "unknown-current", 0)):
            fake.current = current
            _call(adapter, 'refresh', 'current')
            detail = adapter.read_effects()
            self.assertEqual((detail.reason, len(detail.current)), (reason, count))
            if current == "Unlisted":
                self.assertNotIn(detail.current[0].effect, detail.items)
                self.assertRefused("bad-request", lambda: _call(adapter, 'play_effect', detail.current[0].effect.id, PlaySettings()))
        _call(adapter, 'refresh', 'health')  # scheduler reservation remains independent of current/list
        _call(adapter, 'play_effect', expected, PlaySettings())  # unknown current does not block list

    def test_unsafe_oversize_duplicate_lists_disable_effects_without_truncation(self):
        for selectors in (["x" * 97], ["\u202eUnsafe"], ["*Random*"], ["Repeated", "Repeated"],
                          [str(i) for i in range(513)]):
            adapter, fake, clock = adapter_fixture()
            warm(adapter)
            fake.effects = selectors
            _call(adapter, 'refresh', 'effect-list')
            detail = adapter.read_effects()
            self.assertEqual((detail.status, detail.reason, detail.items, detail.revision),
                             ("unavailable", "size-limit", (), None))
            self.assertFalse(adapter.capabilities().effects)
            self.assertEqual(fake.commands, [])

    def test_escaped_response_byte_bound_not_just_item_count(self):
        adapter, fake, clock = adapter_fixture()
        fake.effects = ["\\" * 92 + f"{i:04d}" for i in range(512)]
        warm(adapter)
        self.assertEqual(adapter.read_effects().reason, "size-limit")
        self.assertEqual(adapter.read_effects().items, ())
        self.assertFalse(adapter.capabilities().effects)
        self.assertEqual(fake.commands, [])

    def test_current_refresh_never_renews_successful_list_or_layout(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        listed = adapter._effects.listed
        layout_time = adapter._layout.observed
        clock.advance(901)
        _call(adapter, 'refresh', 'health')
        _call(adapter, 'refresh', 'current')
        self.assertEqual(adapter._effects.listed, listed)
        self.assertEqual(adapter._layout.observed, layout_time)
        self.assertEqual(adapter.read_effects().status, "stale")
        self.assertRefused("cache-stale", lambda: _call(adapter, 'play_effect', adapter._effects.items[0].id, PlaySettings()))

    def test_expired_effect_list_refuses_before_any_lane_wait(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        effect = adapter.read_effects().items[0].id
        clock.advance(901)
        _call(adapter, 'refresh', 'health')
        before, calls = clock().mono, list(fake.requests)
        # Health just used the lane. An expired-list refusal must be cached
        # preflight; entering the lane would spend another .5s before refusing.
        self.assertRefused("cache-stale", lambda: _call(adapter, 'play_effect', effect, PlaySettings()))
        self.assertEqual(clock().mono, before)
        self.assertEqual(fake.requests, calls)


class PairingTests(ErrorAssertions, unittest.TestCase):
    def test_pairing_state_validation_does_not_clear_old_quarantine(self):
        adapter, fake, clock = adapter_fixture(authorized=False, store=lambda *_a, **_k: True)
        adapter._obs = replace(adapter.observe(), ambiguous=True)
        _call(adapter, 'pairing_start')
        fake.button()
        adapter.pairing_tick()
        self.assertTrue(adapter.pairing_status())
        self.assertTrue(adapter.observe().ambiguous)
        self.assertEqual(adapter._state, (True, 100))
        self.assertEqual(fake.commands, [])
        self.assertIsNone(adapter.read_frame()["frame"])

    def test_actual_poll_spacing_includes_shared_lane_wait(self):
        adapter, fake, clock = adapter_fixture(authorized=False, store=lambda *_a, **_k: True)
        adapter._lane.call(lambda _: None, deadline=3, is_current=lambda: True)
        _call(adapter, 'pairing_start')
        adapter.pairing_tick()  # POST after .5s pacing wait, button window closed
        self.assertEqual(clock().mono, .5)
        clock.advance(1.5)
        adapter.pairing_tick()
        self.assertEqual(fake.auth_requests, 1)
        clock.advance(.5)
        adapter.pairing_tick()
        self.assertEqual(fake.auth_requests, 2)

    def test_button_job_validation_storage_and_repeat_deadline(self):
        saved = []
        def store(owner, material, *, deadline, is_current):
            self.assertTrue(is_current())
            self.assertLess(clock().mono, deadline)
            saved.append(owner)  # never retain material
            return True
        adapter, fake, clock = adapter_fixture(authorized=False, store=store)
        self.assertEqual(_call(adapter, 'pairing_start').pairing.body(), dict(contract_version=3, paired=False))
        deadline = adapter._job[0]
        adapter.pairing_tick()  # button not yet held
        self.assertFalse(adapter.pairing_status())
        adapter.pairing_tick()
        self.assertEqual(fake.auth_requests, 1)
        clock.advance(2)
        self.assertEqual(_call(adapter, 'pairing_start').pairing.status, 202)
        self.assertEqual(adapter._job[0], deadline)
        fake.button()
        adapter.pairing_tick()
        self.assertTrue(adapter.pairing_status())
        self.assertEqual(saved, ["reference"])
        before = fake.auth_requests
        self.assertEqual(_call(adapter, 'pairing_start').pairing.status, 200)
        self.assertEqual(fake.auth_requests, before)
        self.assertEqual(fake.commands, [])

    def test_failure_late_storage_cancellation_and_expiry_never_publish_pairing(self):
        for failure in ("false", "raise", "late", "cancel", "validate", "expiry"):
            with self.subTest(failure=failure):
                def store(owner, material, *, deadline, is_current):
                    if failure == "raise":
                        raise RuntimeError("synthetic storage exception")
                    if failure == "late":
                        clock.advance(30)
                    if failure == "cancel":
                        adapter.invalidate()
                    return failure != "false"
                adapter, fake, clock = adapter_fixture(authorized=False, store=store)
                _call(adapter, 'pairing_start')
                fake.button()
                if failure == "expiry":
                    clock.advance(29)
                    _call(adapter, 'pairing_start')
                    clock.advance(1)
                if failure == "validate":
                    fake.fault = "unauthorized"
                adapter.pairing_tick()
                self.assertFalse(adapter.pairing_status())
                self.assertFalse(adapter.truth().paired)
                self.assertEqual(fake.commands, [])
                if failure == "expiry":
                    self.assertEqual(fake.auth_requests, 0)

    def test_late_network_completion_cannot_store_or_accept_authority(self):
        stored = []
        adapter, fake, clock = adapter_fixture(authorized=False, store=lambda *_a, **_k: stored.append(True) or True)
        _call(adapter, 'pairing_start')
        fake.button()
        fake.after = lambda *_: clock.advance(30)
        adapter.pairing_tick()
        self.assertFalse(adapter.pairing_status())
        self.assertEqual(stored, [])

    def test_uncertain_authorization_post_never_retries_creation(self):
        adapter, fake, clock = adapter_fixture(authorized=False, store=lambda *_a, **_k: True)
        _call(adapter, 'pairing_start')
        def lose_reply(*_):
            raise TimeoutError("synthetic lost authorization response")
        fake.button()
        fake.after = lose_reply
        adapter.pairing_tick()
        clock.advance(2)
        adapter.pairing_tick()
        self.assertEqual(fake.auth_requests, 1)
        self.assertFalse(adapter.pairing_status())
        self.assertIsNone(adapter._job)


class RoundTwoTransportTests(ErrorAssertions, unittest.TestCase):
    def test_poller_contention_preserves_all_caches_and_generation(self):
        for timing in ("pacing-wait", "before-send", "after-reply"):
            with self.subTest(timing=timing):
                adapter, fake, clock = adapter_fixture()
                warm(adapter)
                good = frame(adapter, settings=PlaySettings(brightness=100))
                saved = _call(adapter, 'apply_colours', good).frame
                observation, layout, effects = adapter.observe(), adapter.read_layout(), adapter.read_effects()
                generation = adapter._generation
                entered, release = threading.Event(), threading.Event()
                outcomes = []
                def barrier(*_):
                    entered.set()
                    if not release.wait(5):
                        raise AssertionError("test barrier deadline")
                if timing == "pacing-wait":
                    def wait(seconds):
                        barrier()
                        clock.advance(seconds)
                    adapter._lane.wait = wait
                elif timing == "before-send":
                    fake.before = barrier
                else:
                    fake.after = barrier
                def worker():
                    try:
                        outcomes.append(_call(adapter, 'apply_colours', good))
                    except Exception as error:
                        outcomes.append(type(error).__name__)
                thread = threading.Thread(target=worker)
                thread.start()
                try:
                    self.assertTrue(entered.wait(5))
                    calls = len(fake.requests)
                    for surface in ("health", "layout", "effect-list", "current"):
                        _call(adapter, 'refresh', surface)
                    self.assertEqual(len(fake.requests), calls)
                    self.assertEqual(adapter.observe(), observation)
                    self.assertEqual(adapter.read_layout(), layout)
                    self.assertEqual(adapter.read_effects(), effects)
                    self.assertEqual(adapter.read_frame()["frame"], saved)
                    self.assertEqual(adapter._generation, generation)
                    self.assertEqual(adapter.truth().state, "ready")
                finally:
                    release.set()
                    thread.join(5)
                self.assertFalse(thread.is_alive())
                self.assertEqual(len(outcomes), 1)
                self.assertIsInstance(outcomes[0], DispatchResult)
                self.assertEqual((outcomes[0].outcome, outcomes[0].error), ('accepted', None))
                self.assertIsInstance(outcomes[0].frame, dict)
                self.assertFalse(adapter.observe().ambiguous)
                _call(adapter, 'refresh', 'health')  # reserved observation capacity drains before output
                _call(adapter, 'set_power', False)

    def test_throttled_poll_does_not_cancel_or_poison_caches(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        _call(adapter, 'apply_colours', frame(adapter))
        generation, saved = adapter._generation, adapter.read_frame()["frame"]
        layout, effects, health = adapter.read_layout(), adapter.read_effects(), adapter.observe().direct_health
        fake.reply_status, fake.retry_after = 429, 7
        for surface in ("health", "layout", "effect-list", "current"):
            _call(adapter, 'refresh', surface)
        self.assertEqual(adapter._generation, generation)
        self.assertEqual(adapter.read_frame()["frame"], saved)
        self.assertEqual(adapter.read_layout(), layout)
        self.assertEqual(adapter.read_effects(), effects)
        self.assertEqual(adapter.observe().direct_health, health)
        self.assertEqual(adapter.observe().checked_at, clock().wall)
        self.assertEqual(adapter.truth().state, "ready")

    def test_first_definitive_health_failure_marks_offline_and_cancels(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        _call(adapter, 'apply_colours', frame(adapter))
        generation, saved = adapter._generation, adapter.read_frame()["frame"]
        fake.fault = "offline"
        _call(adapter, 'refresh', 'health')
        self.assertEqual(adapter.truth().state, "offline")
        self.assertTrue(adapter.pairing_status())
        self.assertFalse(adapter.observe().ambiguous)
        self.assertEqual(adapter._generation, generation + 1)
        self.assertIsNone(adapter.read_frame()["frame"])
        fake.fault = None
        _call(adapter, 'refresh', 'health')
        self.assertEqual(adapter.truth().state, "ready")

    def test_transient_credential_load_is_retried_without_repairing(self):
        adapter, fake, clock = adapter_fixture(load=False)
        attempts = []
        def load():
            attempts.append(True)
            if len(attempts) == 1:
                raise OSError("synthetic private-store failure")
            return fake.load()
        adapter._load = load
        _call(adapter, 'refresh', 'health')
        self.assertFalse(adapter.pairing_status())
        _call(adapter, 'refresh', 'health')
        self.assertTrue(adapter.pairing_status())
        self.assertEqual(len(attempts), 2)
        self.assertEqual(fake.auth_requests, 0)

    def test_bulk_spacing_independent_of_http_spacing(self):
        clock = ManualClock()
        lane = ControllerLane(clock, clock.advance)
        times = []
        for _ in range(3):
            lane.call(lambda _: times.append(clock().mono), bulk=True,
                      deadline=clock().mono + 3, is_current=lambda: True)
        self.assertEqual(times, [0, 1, 2])

    def test_retry_after_large_finite_values_are_capped_not_retried_early(self):
        clock = ManualClock()
        lane = ControllerLane(clock, clock.advance)
        for retry_after in (60, 61, 600, 1000000):
            lane.failed(retry_after)
            self.assertEqual(lane._blocked - clock().mono, 60)
            self.assertRefused("deadline-exceeded", lambda: lane.call(
                lambda _: self.fail("early retry"), deadline=clock().mono + 3,
                is_current=lambda: True))

    def test_inner_listed_only_request_refuses_before_lane(self):
        adapter, fake, clock = adapter_fixture(listed=True)
        def lane(*_args, **_kwargs):
            self.fail("listed-only request reached rate lane")
        adapter._lane.call = lane
        self.assertRefused("listed-only", lambda: adapter._request(
            "PUT", "/state", body=dict(on=dict(value=False)),
            deadline=clock().mono + 3, current=lambda: True))
        self.assertEqual(fake.requests, [])

    def test_pending_pairing_tick_listed_guard_keeps_job_inert(self):
        adapter, fake, clock = adapter_fixture(authorized=False, store=lambda *_a, **_k: True)
        _call(adapter, 'pairing_start')
        pending = adapter._job
        adapter.config = replace(adapter.config, listed_only=True)
        adapter.pairing_tick()
        self.assertIs(adapter._job, pending)
        self.assertEqual(fake.auth_requests, 0)

    def test_pairing_canceled_after_validation_never_calls_store(self):
        stored = []
        adapter, fake, clock = adapter_fixture(authorized=False, store=lambda *_a, **_k: stored.append(True) or True)
        validate = adapter._validate_state
        def cancel(value):
            validate(value)
            adapter.invalidate()
        adapter._validate_state = cancel
        _call(adapter, 'pairing_start')
        fake.button()
        adapter.pairing_tick()
        self.assertEqual(stored, [])
        self.assertFalse(adapter.pairing_status())

    def test_nanoleaf_suite_is_in_shared_ci_gate(self):
        root = Path(__file__).resolve().parents[1]
        runner = (root / "scripts/test.sh").read_text()
        # The shared runner executes every tests/test_*.py suite (scripts/test.sh glob).
        self.assertIn("suites=(tests/test_*.py)", runner)
        self.assertIn('python3 -m unittest discover -s tests -p "$(basename -- "$suite")"', runner)
        self.assertTrue((root / "tests/test_adapter_nanoleaf.py").is_file())
        self.assertIn("run: ./scripts/test.sh", (root / ".github/workflows/test.yml").read_text())


class TransportTests(ErrorAssertions, unittest.TestCase):
    def test_public_observation_times_use_decimal_ties(self):
        for wall, expected in ((1800704628.49265, 1800704628.4926),
                               (1800704628.49255, 1800704628.4926)):
            for surface in ("health", "layout", "effect-list"):
                with self.subTest(wall=wall, surface=surface):
                    adapter, _, clock = adapter_fixture()
                    self.assertIsNone(_call(adapter, 'refresh', 'health').error)
                    clock.advance(1)  # clear the fake transport's pacing slot
                    clock.wall = wall
                    mono = clock().mono
                    self.assertIsNone(_call(adapter, 'refresh', surface).error)
                    observed = (adapter.observe().checked_at if surface == "health" else
                                adapter.read_layout().observed_at if surface == "layout" else
                                adapter.read_effects().observed_at)
                    self.assertEqual(observed, expected)
                    self.assertEqual(clock().wall, wall)
                    self.assertEqual(clock().mono, mono)

    def test_public_wall_times_are_rounded_without_rounding_validity_clock(self):
        clock = ManualClock(wall=1000.123456, mono=.123456)
        adapter, fake, _ = adapter_fixture(clock=clock)
        warm(adapter)
        self.assertEqual(adapter.observe().checked_at, 1000.1235)
        self.assertEqual(adapter._layout.observed.mono, .623456)
        for value in (adapter.read_layout().observed_at, adapter.read_effects().observed_at):
            self.assertEqual(value, round(value, 4))

    def test_concurrent_lane_call_cannot_overlap_inflight_transport(self):
        clock = ManualClock()
        lane = ControllerLane(clock, clock.advance)
        entered, release = threading.Event(), threading.Event()
        outcomes = []
        def operation(timeout):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("test barrier deadline")
            outcomes.append("completed")
        def worker():
            try:
                lane.call(operation, deadline=3, is_current=lambda: True)
            except Exception:
                outcomes.append("failed")
        thread = threading.Thread(target=worker)
        thread.start()
        try:
            self.assertTrue(entered.wait(5))
            self.assertRefused("deadline-exceeded", lambda: lane.call(lambda _: None,
                               deadline=3, is_current=lambda: True))
        finally:
            release.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(outcomes, ["completed"])

    def test_shared_rate_lane_bulk_spacing_and_no_bursts(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        _call(adapter, 'apply_colours', frame(adapter))
        _call(adapter, 'apply_colours', frame(adapter))
        times = [at for _, _, at in fake.requests]
        self.assertTrue(all(b - a >= .5 for a, b in zip(times, times[1:])))
        bulk_times = [command.at for command in fake.commands if command.points]
        self.assertGreaterEqual(bulk_times[1] - bulk_times[0], 1)
        self.assertEqual(fake.max_in_flight, 1)
        # A second caller sharing the physical lane cannot overlap a request.
        lane = ControllerLane(clock, clock.advance)
        outcomes = []
        def outer(timeout):
            self.assertRefused("deadline-exceeded", lambda: lane.call(lambda _: None,
                               deadline=clock().mono + 3, is_current=lambda: True))
            outcomes.append("serialized")
        lane.call(outer, deadline=clock().mono + 3, is_current=lambda: True)
        self.assertEqual(outcomes, ["serialized"])

    def test_throttle_retry_after_and_backoff_no_blind_retry(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        fake.reply_status, fake.retry_after = 429, 7
        _call(adapter, 'refresh', 'health')
        attempts = len(fake.requests)
        fake.reply_status = None
        _call(adapter, 'refresh', 'health')  # cannot fit the cooldown inside its 3s budget
        self.assertEqual(len(fake.requests), attempts)
        clock.advance(7)
        _call(adapter, 'refresh', 'health')
        self.assertEqual(adapter.truth().state, "ready")
        lane = ControllerLane(clock, clock.advance)
        for delay in (1, 2, 4, 8, 16, 30, 30):
            lane.failed(float("nan"))
            self.assertEqual(lane._blocked - clock().mono, delay)

    def test_json_duplicate_nonfinite_surrogate_and_raw_byte_bound(self):
        for raw in (b'{"on":{},"on":{}}', b'{"unused":NaN}', b'{"unused":"\\ud800"}',
                    b"x" * (MAX_RAW_BYTES + 1)):
            adapter, fake, clock = adapter_fixture()
            warm(adapter)
            fake.raw_reply = raw
            _call(adapter, 'refresh', 'effect-list')
            self.assertEqual(adapter.read_effects().reason, "size-limit")
            self.assertFalse(adapter.capabilities().effects)

    def test_passive_projections_redaction_and_no_inert_constructor_io(self):
        adapter, fake, clock = adapter_fixture()
        self.assertEqual(fake.requests, [])
        warm(adapter)
        calls = list(fake.requests)
        public = [adapter.observe(), adapter.truth(), adapter.capabilities(), adapter.read_layout(),
                  adapter.read_effects(), adapter.read_frame(), adapter.pairing_status()]
        self.assertEqual(fake.requests, calls)
        for value in (public, fake.commands, fake.requests, adapter):
            self.assertNotIn("synthetic-fixture-only", repr(value))
            self.assertNotIn("auth_token", repr(value))
        fake.fault = "timeout-after-write"
        self.assertRefused("ambiguous-command", lambda: _call(adapter, 'set_power', False))
        self.assertFalse(adapter.read_frame()["frame"])

    def test_transport_traceback_is_sanitized_before_formatting(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        def fail(*_):
            raise OSError("synthetic-sensitive-error-payload")
        fake.before = fail
        result = _call(adapter, 'set_power', False)
        self.assertIsInstance(result, DispatchResult)
        self.assertEqual((result.outcome, result.error), ('uncertain', 'ambiguous-command'))
        self.assertNotIn('synthetic-sensitive-error-payload', repr(result))
        self.assertFalse(hasattr(result, '__context__'))


if __name__ == "__main__":
    unittest.main()
