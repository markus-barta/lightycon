"""Nanoleaf protocol, ownership, custody and cache tests; entirely in process."""

from copy import deepcopy
from dataclasses import replace
import math
import threading
import traceback
import unittest

from service.adapters.base import (
    AdapterConfig, AdapterError, ColourFrame, MAX_RAW_BYTES, PlaySettings,
    Sample, revision,
)
from service.adapters.memory import ManualClock
from service.adapters.nanoleaf import ControllerLane, NanoleafAdapter, colour_rgb, panel_layout
from fakes.nanoleaf_fake import NanoleafFake, canvas_layout
from test_adapter_interface import AdapterConformance, ErrorAssertions


def adapter_fixture(*, clock=None, listed=False, authorized=True, verified=True,
                    irregular=False, load=True, store=None, **options):
    clock = clock or ManualClock()
    fake = NanoleafFake(clock, authorized=authorized, irregular=irregular)
    ids = tuple(row["panelId"] for row in fake.layout["layout"]["positionData"])
    adapter = NanoleafAdapter(AdapterConfig("panels", "nanoleaf", listed_only=listed),
                              transport=fake, clock=clock, wait=clock.advance,
                              load_credential=fake.load if load else None, store=store,
                              reviewed_panels=ids, verified_canvas=verified, **options)
    return adapter, fake, clock


def warm(adapter):
    for surface in ("health", "layout", "effect-list", "current"):
        adapter.refresh(surface)


def frame(adapter, *, settings=None, colour=None):
    layout = adapter.read_layout()
    return ColourFrame(.125, settings or PlaySettings(),
                       tuple(Sample(point["id"], dict(colour or {"hue": 0, "sat": 100}))
                             for point in layout.path["points"]), layout.revision)


class NanoleafConformance(AdapterConformance, unittest.TestCase):
    @staticmethod
    def make_adapter(clock, listed_only):
        # Generic conformance scripts hold observation time at each boundary.
        # The independent virtual wire clock drains paced I/O between script
        # steps. Dedicated tests below use one clock for both and prove pacing.
        wire_clock = ManualClock()
        fake = NanoleafFake(wire_clock)
        return NanoleafAdapter(AdapterConfig("panels", "nanoleaf", listed_only=listed_only),
                               transport=fake, clock=clock, load_credential=fake.load,
                               lane=ControllerLane(wire_clock, wire_clock.advance),
                               reviewed_panels=(11, 12), verified_canvas=True)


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
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        detail = adapter.read_layout()
        self.assertEqual(detail.geometry, dict(type="nanoleaf", global_orientation=0, panels=[
            dict(id=11, x=0, y=0, orientation=0, side_length=100, shape="square", renderable=True),
            dict(id=12, x=0, y=100, orientation=0, side_length=100, shape="square", renderable=True)]))
        self.assertEqual(detail.path, dict(rule="clockwise-v1", coordinate_space="normalized-device",
                                          aspect=.5, points=[
            dict(id="panel:11", x=.5, y=.25, position=0, placed="device"),
            dict(id="panel:12", x=.5, y=.75, position=.5, placed="device")]))
        self.assertEqual(detail.revision, revision(dict(geometry=detail.geometry, path=detail.path)))
        self.assertTrue(adapter.capabilities().spatial)
        fake.layout["layout"]["positionData"].reverse()
        adapter.refresh("layout")
        self.assertEqual(adapter.read_layout().revision, detail.revision)

    def test_irregular_rotated_control_squares_and_independent_geometry(self):
        adapter, fake, clock = adapter_fixture(irregular=True)
        warm(adapter)
        layout = adapter.read_layout()
        self.assertEqual(layout.geometry["global_orientation"], 270)
        self.assertEqual([p["orientation"] for p in layout.geometry["panels"]], [0, 0, 315])
        self.assertEqual([p["side_length"] for p in layout.geometry["panels"]], [100, 100, 50])
        self.assertEqual([p["id"] for p in layout.path["points"]], ["panel:19", "panel:12", "panel:11"])
        # Native bounds: [-50, 150+25*sqrt(2)] x [-50,150].
        # A clockwise 270-degree global rotation swaps those two extents.
        self.assertEqual(layout.path["aspect"], round(200 / (200 + 25 * math.sqrt(2)), 4))
        self.assertEqual([(p["x"], p["y"], p["position"]) for p in layout.path["points"]],
                         [(.75, .1502, .0869), (.75, .7876, .3987), (.25, .7876, .6013)])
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
        self.assertEqual([p["side_length"] for p in layout.geometry["panels"]], [1, 1, 1])
        self.assertFalse(layout.geometry["panels"][2]["renderable"])
        self.assertEqual(len(layout.path["points"]), 2)
        self.assertEqual(layout.path["aspect"], .0099)
        fake.layout["layout"]["positionData"][2]["shapeType"] = 65535
        adapter.refresh("layout")
        self.assertEqual(adapter.read_layout().geometry["panels"][2]["shape"], "unknown")
        self.assertFalse(adapter.capabilities().spatial)
        self.assertRefused("unsupported", lambda: adapter.apply_colours(frame(adapter)))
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
            self.assertRefused("unsupported", lambda: adapter.apply_colours(frame(adapter)))
            self.assertEqual(fake.commands, [])
            # Native effects are independent of spatial fixture acceptance.
            adapter.play_effect(adapter.read_effects().items[0].id, PlaySettings())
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
                adapter.refresh("layout")
                detail = adapter.read_layout()
                self.assertEqual((detail.status, detail.reason, detail.observed_at, detail.geometry),
                                 ("unavailable", reason, None, None))
                self.assertRefused("layout-size-limit" if reason == "size-limit" else "cache-stale",
                                   lambda: adapter.apply_colours(old))
                self.assertEqual(fake.commands, [])

    def test_layout_change_invalidates_inflight_frame_without_enrollment(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        old = frame(adapter)
        adapter.apply_colours(old)
        fake.layout["layout"]["positionData"][1]["x"] = 50
        adapter.refresh("layout")
        self.assertIsNone(adapter.read_frame()["frame"])
        before = list(fake.commands)
        self.assertRefused("cache-stale", lambda: adapter.apply_colours(old))
        self.assertEqual(fake.commands, before)

    def test_transient_failure_preserves_cache_but_revocation_drops_authority(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        digest = adapter.read_layout().revision
        fake.fault = "offline"
        adapter.refresh("layout")
        self.assertEqual((adapter.read_layout().status, adapter.read_layout().reason,
                          adapter.read_layout().revision), ("stale", "device-unreachable", digest))
        self.assertTrue(adapter.pairing_status())
        fake.fault = "unauthorized"
        adapter.refresh("health")
        self.assertFalse(adapter.pairing_status())
        self.assertEqual(adapter.read_layout().reason, "not-paired")
        fake.fault = None
        adapter.refresh("health")
        self.assertFalse(adapter.pairing_status())  # no reload or automatic pairing


class OutputTests(ErrorAssertions, unittest.TestCase):
    def test_exact_temporary_bulk_rgb_master_brightness_and_numeric_order(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        result = adapter.apply_colours(frame(adapter, settings=PlaySettings(brightness=37)))
        self.assertEqual(fake.commands[-1].fields, ((11, 255, 0, 0), (12, 255, 0, 0)))
        self.assertEqual(fake.commands[-1].points, ("panel:11", "panel:12"))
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
        saved = adapter.apply_colours(good)
        calls = list(fake.requests)
        for invalid, word in ((replace(good, samples=good.samples[::-1]), "bad-request"),
                              (replace(good, samples=good.samples[:1]), "bad-request"),
                              (replace(good, samples=good.samples * 901), "bad-request"),
                              (replace(good, layout_revision="0" * 64), "cache-stale"),
                              (replace(good, settings=PlaySettings(brightness=True)), "bad-request"),
                              (replace(good, phase=float("nan")), "bad-request"),
                              (replace(good, samples=(object(),)), "bad-request"),
                              (replace(good, samples=(Sample("panel:11", dict(hue=.01, sat=100)),)), "bad-request")):
            self.assertRefused(word, lambda: adapter.apply_colours(invalid))
        self.assertEqual(fake.requests, calls)
        self.assertEqual(adapter.read_frame()["frame"], saved)

    def test_expired_layout_during_rate_wait_blocks_before_first_write(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        good = frame(adapter)
        # Health is refreshed close to layout expiry; only the layout ages out
        # while the reserved wire slot waits. No illumination is allowed.
        clock.advance(adapter._layout.observed.mono + 899.9 - clock().mono)
        adapter.refresh("health")
        calls = list(fake.commands)
        self.assertRefused("cache-stale", lambda: adapter.apply_colours(good))
        self.assertEqual(fake.commands, calls)

    def test_partial_batch_definitive_failure_is_quarantined(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        fake.after = lambda *_: setattr(fake, "reply_status", 429)
        self.assertRefused("ambiguous-command", lambda: adapter.apply_colours(frame(adapter)))
        self.assertEqual(len(fake.commands), 1)
        self.assertIsNone(adapter.read_frame()["frame"])
        self.assertEqual(adapter.truth().connection["blocked"], "ambiguous-command")

    def test_sync_and_lease_guards_are_rechecked_after_pacing(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        good = frame(adapter)
        def wait(seconds):
            clock.advance(seconds)
            adapter._obs = replace(adapter._obs, external_sync=True)
        adapter._lane.wait = wait
        self.assertRefused("syncing", lambda: adapter.apply_colours(good))
        self.assertEqual(fake.commands, [])
        self.assertRefused("syncing", lambda: adapter.set_power(False))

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

    def test_timeout_and_generation_change_quarantine_without_frame_publication(self):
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
                self.assertRefused("ambiguous-command", lambda: adapter.apply_colours(good))
                self.assertIsNone(adapter.read_frame()["frame"])
                self.assertEqual(adapter.truth().connection["blocked"], "ambiguous-command")
                before = list(fake.commands)
                fake.fault = None
                adapter.refresh("health")
                self.assertRefused("ambiguous-command", lambda: adapter.apply_colours(good))
                self.assertEqual(fake.commands, before)

    def test_off_and_native_look_ignore_layout_and_effect_caches(self):
        adapter, fake, clock = adapter_fixture()
        adapter.refresh("health")
        adapter.set_power(False)
        self.assertEqual(fake.commands[-1].operation, "off")
        adapter.set_power(True, colour=dict(ct=370))
        self.assertEqual(fake.state["brightness"], dict(value=79, duration=2))
        self.assertEqual(fake.state["ct"], dict(value=2703))
        self.assertIsNone(adapter.read_frame()["frame"])

    def test_listed_only_two_independent_controllers_zero_mutations(self):
        active, first, clock = adapter_fixture()
        listed, second, _ = adapter_fixture(clock=clock, listed=True, store=lambda *_a, **_k: True)
        warm(active)
        warm(listed)
        active.apply_colours(frame(active))
        before = list(second.requests)
        for action in (listed.pairing_start, lambda: listed.set_power(False), lambda: listed.set_power(True),
                       lambda: listed.apply_colours(frame(listed)),
                       lambda: listed.play_effect(listed.read_effects().items[0].id, PlaySettings())):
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


class EffectsTests(ErrorAssertions, unittest.TestCase):
    def test_ids_exact_selectors_unknown_unlisted_and_known_none_current(self):
        adapter, fake, clock = adapter_fixture()
        fake.effects = ["Case", "case", "Same ", "Same"]
        warm(adapter)
        effects = adapter.read_effects()
        self.assertEqual([item.id for item in effects.items], sorted(item.id for item in effects.items))
        expected = "nanoleaf:" + revision(["nanoleaf", "Same "])
        adapter.play_effect(expected, PlaySettings(brightness=23))
        self.assertEqual(fake.commands[-1].fields, ("Same ",))
        for current, reason, count in (("Unlisted", None, 1), ("*Solid*", None, 1),
                                       ("*Static*", None, 1), (None, "unknown-current", 0),
                                       ("*Unknown*", "unknown-current", 0)):
            fake.current = current
            adapter.refresh("current")
            detail = adapter.read_effects()
            self.assertEqual((detail.reason, len(detail.current)), (reason, count))
            if current == "Unlisted":
                self.assertNotIn(detail.current[0].effect, detail.items)
                self.assertRefused("bad-request", lambda: adapter.play_effect(detail.current[0].effect.id, PlaySettings()))
        adapter.play_effect(expected, PlaySettings())  # unknown current does not block list

    def test_unsafe_oversize_duplicate_lists_disable_effects_without_truncation(self):
        for selectors in (["x" * 97], ["\u202eUnsafe"], ["*Random*"], ["Repeated", "Repeated"],
                          [str(i) for i in range(513)]):
            adapter, fake, clock = adapter_fixture()
            warm(adapter)
            fake.effects = selectors
            adapter.refresh("effect-list")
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
        adapter.refresh("health")
        adapter.refresh("current")
        self.assertEqual(adapter._effects.listed, listed)
        self.assertEqual(adapter._layout.observed, layout_time)
        self.assertEqual(adapter.read_effects().status, "stale")
        self.assertRefused("cache-stale", lambda: adapter.play_effect(adapter._effects.items[0].id, PlaySettings()))


class PairingTests(ErrorAssertions, unittest.TestCase):
    def test_actual_poll_spacing_includes_shared_lane_wait(self):
        adapter, fake, clock = adapter_fixture(authorized=False, store=lambda *_a, **_k: True)
        adapter._lane.call(lambda _: None, deadline=3, is_current=lambda: True)
        adapter.pairing_start()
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
        self.assertEqual(adapter.pairing_start().body(), dict(contract_version=3, paired=False))
        deadline = adapter._job[0]
        adapter.pairing_tick()  # button not yet held
        self.assertFalse(adapter.pairing_status())
        adapter.pairing_tick()
        self.assertEqual(fake.auth_requests, 1)
        clock.advance(2)
        self.assertEqual(adapter.pairing_start().status, 202)
        self.assertEqual(adapter._job[0], deadline)
        fake.button()
        adapter.pairing_tick()
        self.assertTrue(adapter.pairing_status())
        self.assertEqual(saved, ["reference"])
        before = fake.auth_requests
        self.assertEqual(adapter.pairing_start().status, 200)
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
                adapter.pairing_start()
                fake.button()
                if failure == "expiry":
                    clock.advance(29)
                    adapter.pairing_start()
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
        adapter.pairing_start()
        fake.button()
        fake.after = lambda *_: clock.advance(30)
        adapter.pairing_tick()
        self.assertFalse(adapter.pairing_status())
        self.assertEqual(stored, [])

    def test_uncertain_authorization_post_never_retries_creation(self):
        adapter, fake, clock = adapter_fixture(authorized=False, store=lambda *_a, **_k: True)
        adapter.pairing_start()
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


class TransportTests(ErrorAssertions, unittest.TestCase):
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
        adapter.apply_colours(frame(adapter))
        adapter.apply_colours(frame(adapter))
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
        adapter.refresh("health")
        attempts = len(fake.requests)
        fake.reply_status = None
        adapter.refresh("health")  # cannot fit the cooldown inside its 3s budget
        self.assertEqual(len(fake.requests), attempts)
        clock.advance(7)
        adapter.refresh("health")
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
            adapter.refresh("effect-list")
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
        self.assertRefused("ambiguous-command", lambda: adapter.set_power(False))
        self.assertFalse(adapter.read_frame()["frame"])

    def test_transport_traceback_is_sanitized_before_formatting(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        def fail(*_):
            raise OSError("synthetic-sensitive-error-payload")
        fake.before = fail
        try:
            adapter.set_power(False)
        except AdapterError as error:
            rendered = "".join(traceback.format_exception(error))
            self.assertNotIn("synthetic-sensitive-error-payload", rendered)
            self.assertEqual(error.body(), dict(error="ambiguous-command"))
        else:
            self.fail("expected fixed error")


if __name__ == "__main__":
    unittest.main()
