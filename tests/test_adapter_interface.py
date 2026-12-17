"""Reusable adapter conformance. Production workers supply make_adapter().

No real credentials, LAN access or service/farbspiel.py imports are involved.
Run with: python3 -m unittest discover -s tests -p 'test_adapter_interface.py'
"""

from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
import unittest

from service.adapters.base import (
    Adapter, AdapterConfig, AdapterError, ColourFrame, DispatchContext, DispatchResult, EffectRef, ERROR_STATUS,
    Moment, PlaySettings, RouteObservation, Sample, connection_truth, fresh, fresh_at_request, revision,
)
from service.adapters.memory import (
    FakeHACore, ManualClock, MemoryAdapter, MemoryPairing, make_memory_adapter,
)
from service.lights import DeviceRef, LightConfig, LightRegistry


def _call(adapter, method, *args, **kwargs):
    """Fixture admission stands in for the controller's complete request receipt."""
    context = DispatchContext.from_receipt(adapter.clock(), lambda: True)
    return getattr(adapter, method)(*args, context=context, **kwargs)


class ErrorAssertions:
    def assertRefused(self, word, action):
        try:
            result = action()
        except AdapterError as error:
            self.assertEqual(error.word, word)
            self.assertEqual(error.body(), {"error": word})
            self.assertEqual(str(error), word)
        else:
            self.assertIsInstance(result, DispatchResult)
            self.assertEqual((result.outcome, result.error, result.frame, result.pairing),
                             ("not-sent", word, None, None))


class DispatchResultTests(unittest.TestCase):
    def test_uncertain_allows_only_ambiguity_or_higher_truth_precedence(self):
        for word in ("ambiguous-command", "syncing", "sync-unknown"):
            with self.subTest(word=word):
                result = DispatchResult("uncertain", cancelled=True, quarantine_epoch=7,
                    error=word, components=("accepted", "uncertain", "not-sent"))
                self.assertEqual((result.outcome, result.error, result.cancelled, result.quarantine_epoch),
                                 ("uncertain", word, True, 7))
                self.assertEqual(result.components, ("accepted", "uncertain", "not-sent"))
                self.assertIsNone(result.frame)
                self.assertIsNone(result.pairing)

    def test_uncertain_rejects_every_other_error(self):
        invalid = sorted(set(ERROR_STATUS) - {"ambiguous-command", "syncing", "sync-unknown"})
        for word in [*invalid, None, "unknown-error"]:
            with self.subTest(word=word), self.assertRaises(ValueError):
                DispatchResult("uncertain", cancelled=True, quarantine_epoch=7,
                               error=word, components=("uncertain",))

    def test_uncertain_always_requires_cancellation_and_a_positive_integer_epoch(self):
        for word in ("ambiguous-command", "syncing", "sync-unknown"):
            for cancelled, epoch in ((False, 7), (1, 7), (True, None), (True, 0),
                                     (True, -1), (True, True), (True, 1.0)):
                with self.subTest(word=word, cancelled=cancelled, epoch=epoch), self.assertRaises(ValueError):
                    DispatchResult("uncertain", cancelled=cancelled, quarantine_epoch=epoch,
                                   error=word, components=("uncertain",))


class AdapterConformance(ErrorAssertions):
    """Mixin: a worker's make_adapter(clock, listed_only) returns its injected fake.

    The fixture starts authorized, with no background I/O. It exposes its
    configured route and accepts explicitly scheduled refreshes synchronously.
    Workers additionally test their asynchronous dispatch/firmware boundary.
    """

    def setUp(self):
        self.clock = ManualClock()
        self.adapter = self.make_adapter(self.clock, False)
        _call(self.adapter, 'refresh', "health")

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
        _call(self.adapter, 'refresh', "layout")
        _call(self.adapter, 'refresh', "effect-list")
        _call(self.adapter, 'refresh', "current")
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
        _call(self.adapter, 'refresh', "health")
        self.assertEqual(self.adapter.truth().state, "ready")

    def test_layout_validity_revision_and_copy(self):
        if self.adapter.config.mode == "home-assistant":
            return  # the unsupported branch is exercised by capability test
        _call(self.adapter, 'refresh', "layout")
        first = self.adapter.read_layout()
        self.assertEqual(first.status, "ready")
        first.path["points"].clear()
        self.assertTrue(self.adapter.read_layout().path["points"])
        digest = self.adapter.read_layout().revision
        self.clock.advance(900)
        self.assertEqual(self.adapter.read_layout().status, "ready")
        self.clock.advance(.0001)
        self.assertEqual((self.adapter.read_layout().status, self.adapter.read_layout().reason), ("stale", None))
        _call(self.adapter, 'refresh', "layout")
        self.assertEqual(self.adapter.read_layout().revision, digest)

    def test_effect_list_and_current_have_independent_windows(self):
        _call(self.adapter, 'refresh', "effect-list")
        effects = self.adapter.read_effects()
        if effects.status == "unsupported":
            self.assertRefused("unsupported", lambda: _call(self.adapter, 'play_effect', "wled:0", PlaySettings()))
            return
        _call(self.adapter, 'refresh', "current")
        effects = self.adapter.read_effects()
        self.assertEqual(effects.status, "ready")
        self.assertEqual(effects.current[0].effect, None)  # known none, not unknown
        self.assertRefused("bad-request", lambda: _call(self.adapter, 'play_effect', "unknown", PlaySettings()))
        self.clock.advance(30.0001)
        self.assertEqual(self.adapter.read_effects().status, "stale")
        _call(self.adapter, 'refresh', "health")
        # Stale/unknown current does not invalidate a fresh list selection.
        result = _call(self.adapter, 'play_effect', effects.items[0].id, PlaySettings())
        self.assertEqual((result.outcome, result.error), ("accepted", None))
        sent = result.frame
        self.assertEqual(sent["samples"], [])
        self.assertIsNone(sent["sent"]["program"])
        self.assertEqual(sent["sent"]["effect"], {"id": effects.items[0].id, "name": effects.items[0].name})
        self.clock.advance(869.9999)
        _call(self.adapter, 'refresh', "health")
        _call(self.adapter, 'refresh', "current")
        self.assertEqual(self.adapter.read_effects().status, "ready")
        self.clock.advance(.0001)
        _call(self.adapter, 'refresh', "current")
        self.assertEqual(self.adapter.read_effects().status, "stale")
        self.assertRefused("cache-stale", lambda: _call(self.adapter, 'play_effect', effects.items[0].id, PlaySettings()))

    def test_colour_batch_at_phase_and_frame_digest(self):
        _call(self.adapter, 'refresh', "layout")
        layout = self.adapter.read_layout()
        if self.adapter.config.mode == "home-assistant":
            points = ["entity:0", "entity:1"] if self.adapter.config.adapter == "pendant" else ["entity:0"]
        else:
            points = [point["id"] for point in layout.path["points"]]
        frame = ColourFrame(.125, PlaySettings(), tuple(Sample(point, {"hue": 90, "sat": 100}) for point in points), layout.revision)
        dispatch = _call(self.adapter, 'apply_colours', frame)
        self.assertEqual((dispatch.outcome, dispatch.error), ("accepted", None))
        result = dispatch.frame
        self.assertEqual([sample["point"] for sample in result["samples"]], points)
        sent = dict(result["sent"])
        digest = sent.pop("frame")
        self.assertEqual(digest, revision(dict(sent=sent, samples=result["samples"])))
        self.assertEqual(set(sent), {"at", "route", "program", "effect", "brightness", "round",
                                     "offset", "transition", "plays", "direction", "confirmation"})
        self.assertRefused("bad-request", lambda: _call(self.adapter, 'apply_colours', replace(frame, phase=1)))
        self.assertRefused("bad-request", lambda: _call(self.adapter, 'apply_colours', replace(frame, samples=())))
        if self.adapter.config.adapter != "pendant":
            self.assertEqual(self.adapter.read_frame()["frame"], result)
            result["samples"].clear()
            self.assertTrue(self.adapter.read_frame()["frame"]["samples"])

    def test_listed_only_refuses_every_adapter_mutation(self):
        adapter = self.make_adapter(self.clock, True)
        _call(adapter, 'refresh', "health")
        _call(adapter, 'refresh', "layout")
        _call(adapter, 'refresh', "effect-list")
        self.assertEqual(adapter.truth().state, "listed-only")
        self.assertIsNone(adapter.truth().connection["active"])
        self.assertEqual(adapter.capabilities().public(), dict(on_off=False, colour=False,
                         effects=False, spatial=False, brightness=False, pairing="none", transport=None))
        for action in (lambda: _call(adapter, 'set_power', False), lambda: _call(adapter, 'set_power', True),
                       adapter.pairing_start, lambda: _call(adapter, 'play_effect', "invalid", PlaySettings()),
                       lambda: _call(adapter, 'apply_colours', ColourFrame(0, PlaySettings(), ())),
                       adapter.clear_frame, adapter.cancel,
                       lambda: adapter.publish_frame({}, context=DispatchContext(3, lambda: True)),
                       lambda: adapter.configure_connection(mode="direct", fallback=False)):
            self.assertRefused("listed-only", action)

    def test_deadlines_and_supersession_refuse_without_dispatch(self):
        before = list(self.adapter.events)
        # A missing context is a safe refusal, never an implicit fresh deadline.
        self.assertRefused("deadline-exceeded", lambda: self.adapter.set_power(False))
        context = DispatchContext.from_receipt(self.clock(), lambda: True)
        self.clock.advance(3)  # includes the time spent queued before calling
        self.assertRefused("deadline-exceeded", lambda: self.adapter.set_power(False, context=context))
        for current in (False, "unverified"):
            context = DispatchContext(self.clock().mono + 3, lambda: current)
            self.assertRefused("deadline-exceeded", lambda: self.adapter.set_power(False, context=context))
        self.assertEqual(self.adapter.events, before)
        self.assertIsNone(self.adapter.snapshot().quarantine)

    def test_local_cancel_and_frame_clear_have_no_transport_effect(self):
        before = list(self.adapter.events)
        generation = self.adapter.snapshot().generation
        self.assertEqual(self.adapter.clear_frame().outcome, "accepted")
        result = self.adapter.cancel()
        self.assertEqual((result.outcome, result.cancelled), ("accepted", True))
        self.assertGreater(self.adapter.snapshot().generation, generation)
        self.assertEqual(self.adapter.events, before)

    def test_effect_list_valid_is_independent_and_pure(self):
        _call(self.adapter, 'refresh', "effect-list")
        supported = self.adapter.read_effects().status != "unsupported"
        before = list(self.adapter.events)
        self.assertEqual(self.adapter.effect_list_valid(at=self.clock()), supported)
        self.clock.advance(900)
        self.assertEqual(self.adapter.effect_list_valid(at=self.clock()), supported)
        self.clock.advance(.0001)
        self.assertFalse(self.adapter.effect_list_valid(at=self.clock()))
        self.assertEqual(self.adapter.events, before)


class MemoryConformance(AdapterConformance):
    """Synthetic outcome injection and ordering proof belong to memory only."""

    def test_dispatch_classes_and_complete_batch_publication(self):
        self.assertEqual(_call(self.adapter, 'set_power', False).outcome, "accepted")
        for outcome, components in (("not-sent", ()), ("definitely-rejected", ("definitely-rejected",)),
                                    ("known-partial", ("accepted", "definitely-rejected"))):
            self.adapter.queue_dispatch(outcome, components=components)
            result = _call(self.adapter, 'set_power', False)
            self.assertEqual((result.outcome, result.error, result.components),
                             (outcome, "device-unreachable", components))
            self.assertIsNone(result.frame)
            self.assertIsNone(self.adapter.snapshot().quarantine)
        self.adapter.queue_dispatch("uncertain", components=("accepted", "uncertain"))
        result = _call(self.adapter, 'set_power', False)
        snapshot = self.adapter.snapshot()
        self.assertEqual((result.outcome, result.error, result.cancelled),
                         ("uncertain", "ambiguous-command", True))
        self.assertEqual(result.quarantine_epoch, snapshot.quarantine.epoch)
        self.assertEqual(result.components, ("accepted", "uncertain"))
        self.assertTrue(snapshot.quarantine.outputs)
        self.assertTrue(snapshot.quarantine.dispatches)
        self.assertEqual(snapshot.quarantine.route, self.adapter.config.mode)

    def test_stop_and_acknowledgement_never_clear_quarantine(self):
        self.adapter.queue_dispatch("uncertain")
        _call(self.adapter, 'set_power', False)
        epoch = self.adapter.snapshot().quarantine.epoch
        before = list(self.adapter.events)
        result = _call(self.adapter, 'set_power', False, stop=True)
        self.assertEqual((result.outcome, result.error, result.cancelled, result.quarantine_epoch),
                         ("not-sent", "ambiguous-command", True, epoch))
        self.assertEqual(AdapterError(result.error).status, 503)
        self.assertEqual(self.adapter.events, before)
        # Pairing prerequisites acknowledge successfully, without reconciling
        # the physical command. No unrelated successful read qualifies either.
        self.assertEqual(_call(self.adapter, 'pairing_start').outcome, "accepted")
        for surface in ("health", "layout", "effect-list", "current"):
            self.assertEqual(_call(self.adapter, 'refresh', surface).outcome, "accepted")
        self.adapter.configure_connection(mode=self.adapter.config.mode, fallback=True)
        self.assertEqual(self.adapter.snapshot().quarantine.epoch, epoch)
        self.assertTrue(self.adapter.observe().ambiguous)
        self.assertEqual(self.adapter.truth().connection["blocked"], "ambiguous-command")
        result = _call(self.adapter, 'reconcile', epoch=epoch)
        self.assertEqual((result.outcome, result.error, result.quarantine_epoch), ("accepted", None, None))
        self.assertIsNone(self.adapter.snapshot().quarantine)
        self.assertIsNotNone(self.adapter.snapshot().reconciliation)
        if self.adapter.config.adapter != "pendant":
            self.assertIsNone(self.adapter.read_frame()["frame"])


def _suite(adapter, mode):
    class Case(MemoryConformance, unittest.TestCase):
        @staticmethod
        def make_adapter(clock, listed_only):
            return make_memory_adapter(adapter, mode=mode, clock=clock, listed_only=listed_only,
                                       verified_direct=True, direct_authorized=True, ha_bound=True)
    Case.__name__ = "Conformance_" + adapter.replace("-", "_") + "_" + mode.replace("-", "_")
    return Case


for _adapter in ("pendant", "hue", "nanoleaf", "lametric-sky", "wled"):
    for _mode in ("direct", "home-assistant"):
        _case = _suite(_adapter, _mode)
        globals()[_case.__name__] = _case
del _case  # unittest must not collect the last class twice


class BoundaryTests(ErrorAssertions, unittest.TestCase):
    def test_freshness_accepts_observations_newer_than_the_request_time(self):
        for observed, now, valid in ((None, 10, False), (0, 30, True), (0, 30.001, False),
                                     (10, 10, True), (10.04, 10, True), (float("inf"), 10, False)):
            with self.subTest(observed=observed, now=now):
                self.assertIs(fresh_at_request(observed, now, 30), valid)
                # Supplied timestamps keep the strict check: the future is invalid.
                self.assertIs(fresh(observed, now, 30), valid and observed <= now)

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
            _call(adapter, 'refresh', "health")
            return adapter
        first, second = area("area-a"), area("area-b")
        self.assertEqual(_call(first, 'pairing_start').pairing.body(), dict(contract_version=3, paired=False))
        clock.advance(29)
        self.assertEqual(_call(second, 'pairing_start').pairing.status, 202)
        clock.advance(1)
        self.assertFalse(pairing.complete("shared-bridge"))
        self.assertEqual(saves, [])  # repeat did not extend FIRST-202 deadline
        _call(first, 'refresh', "health")
        self.assertEqual(_call(first, 'pairing_start').pairing.status, 202)
        self.assertTrue(pairing.complete("shared-bridge"))
        self.assertTrue(second.truth().paired)
        self.assertTrue(second.pairing_status())
        self.assertEqual(_call(second, 'pairing_start').pairing.status, 200)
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
        self.assertTrue(unsubscribe.ready)
        self.assertEqual(received, [dict(state="on", effect=None, effect_list=["Reference"])])
        received.clear()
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
            _call(adapter, 'refresh', surface)
        digest = adapter.read_layout().revision
        adapter.clock.wall += 100000  # validity uses monotonic observation age
        self.assertEqual(adapter.read_layout().status, "ready")
        adapter.fault(offline=True)
        _call(adapter, 'refresh', "layout")
        self.assertEqual((adapter.read_layout().status, adapter.read_layout().reason,
                          adapter.read_layout().revision), ("stale", "device-unreachable", digest))
        adapter.fault()
        _call(adapter, 'refresh', "health")
        adapter._effects = replace(adapter._effects, unknown_current=True, failed=False)
        effects = adapter.read_effects()
        self.assertEqual((effects.status, effects.reason, effects.current), ("ready", "unknown-current", ()))
        _call(adapter, 'play_effect', effects.items[0].id, PlaySettings())

    def test_native_effect_does_not_depend_on_layout_and_stop_ignores_caches(self):
        adapter = make_memory_adapter("wled")
        _call(adapter, 'refresh', "health")
        _call(adapter, 'refresh', "effect-list")
        _call(adapter, 'play_effect', adapter.read_effects().items[0].id, PlaySettings())
        _call(adapter, 'set_power', False)
        self.assertIsNone(adapter.read_frame()["frame"])
        adapter.fault(external_sync=True)
        self.assertRefused("syncing", lambda: _call(adapter, 'set_power', False))

    def test_default_sky_direct_needs_key_and_unverified_direct_gate(self):
        sky = make_memory_adapter("lametric-sky")
        self.assertEqual((sky.config.mode, sky.truth().state, sky.observe().ha_bound), ("direct", "needs-secret", False))
        direct = make_memory_adapter("lametric-sky", mode="direct", verified_direct=False, direct_authorized=True)
        _call(direct, 'refresh', "health")
        self.assertRefused("unsupported", lambda: _call(direct, 'set_power', True))

    def test_passive_read_and_listed_mutation_capture(self):
        adapter = make_memory_adapter("nanoleaf", listed_only=True)
        for surface in ("health", "layout", "effect-list", "current"):
            _call(adapter, 'refresh', surface)
        before = list(adapter.events)
        for read in (adapter.truth, adapter.observe, adapter.capabilities,
                     adapter.read_layout, adapter.read_effects, adapter.read_frame, adapter.pairing_status):
            read()
        self.assertEqual(adapter.events, before)
        for action in (adapter.pairing_start, lambda: _call(adapter, 'set_power', False),
                       lambda: _call(adapter, 'play_effect', "invalid", PlaySettings()),
                       lambda: _call(adapter, 'apply_colours', ColourFrame(0, PlaySettings(), ()))):
            self.assertRefused("listed-only", action)
        self.assertEqual(adapter.events, before)
        self.assertTrue(all(event.operation == "read" for event in adapter.events))

    def test_invalid_frame_never_changes_completed_snapshot_or_capture(self):
        adapter = make_memory_adapter("wled")
        _call(adapter, 'refresh', "health")
        _call(adapter, 'refresh', "layout")
        layout = adapter.read_layout()
        samples = tuple(Sample(point["id"], dict(ct=370)) for point in layout.path["points"])
        frame = ColourFrame(.125, PlaySettings(), samples, layout.revision)
        result = _call(adapter, 'apply_colours', frame).frame
        before = list(adapter.events)
        for invalid, word in ((replace(frame, layout_revision="0" * 64), "cache-stale"),
                              (replace(frame, samples=samples[::-1]), "bad-request"),
                              (replace(frame, samples=samples * 901), "bad-request"),
                              (replace(frame, samples=(Sample(samples[0].point, dict(hue=360, sat=100)),)), "bad-request"),
                              (replace(frame, samples=(Sample(samples[0].point, dict(hue=.01, sat=100)),)), "bad-request")):
            self.assertRefused(word, lambda: _call(adapter, 'apply_colours', invalid))
        self.assertEqual(adapter.read_frame()["frame"], result)
        self.assertEqual(adapter.events, before)
        adapter.clock.advance(900.0001)
        _call(adapter, 'refresh', "health")
        self.assertRefused("cache-stale", lambda: _call(adapter, 'apply_colours', frame))
        _call(adapter, 'set_power', False)  # Stop/off remains independent of expired layout

    def test_effect_prefix_safety_and_byte_limits(self):
        for effect in ("wled:00", "wled:65536", "nanoleaf:unknown", "ha:" + "A" * 64):
            self.assertRefused("size-limit", lambda: EffectRef(effect, "Reference"))
        for name in ("\u202eUnsafe", "\ud800", "x" * 97, "\U0001f4a1" * 25, " "):
            self.assertRefused("size-limit", lambda: EffectRef("wled:0", name))
        self.assertEqual(EffectRef("wled:65535", "\U0001f4a1" * 24).id, "wled:65535")
        ha = FakeHACore()
        ha.emit("light.reference_0", dict(state="on", effect=None, effect_list=["x" * 97]))
        adapter = make_memory_adapter("lametric-sky", mode="home-assistant", ha_bound=True, ha=ha)
        _call(adapter, 'refresh', "health")
        _call(adapter, 'refresh', "effect-list")
        detail = adapter.read_effects()
        self.assertEqual((detail.status, detail.reason, detail.items), ("unavailable", "size-limit", ()))
        self.assertFalse(adapter.capabilities().effects)

    def test_pairing_mode_refusals_and_wled_offline_authorization(self):
        self.assertEqual(_call(make_memory_adapter("wled", authorized=False), 'pairing_start').pairing.status, 200)
        self.assertRefused("not-paired", lambda: _call(make_memory_adapter("pendant", authorized=False), 'pairing_start'))
        self.assertRefused("needs-secret", lambda: _call(make_memory_adapter("lametric-sky", mode="direct", authorized=False), 'pairing_start'))
        self.assertRefused("ha-unbound", lambda: _call(make_memory_adapter("wled", mode="home-assistant", ha_bound=False), 'pairing_start'))
        self.assertRefused("device-unreachable", lambda: _call(make_memory_adapter("hue", mode="home-assistant"), 'pairing_start'))


class InterfaceV2Tests(ErrorAssertions, unittest.TestCase):
    def test_adapter_coalesces_waiters_and_keeps_latest_look_priority(self):
        adapter = make_memory_adapter("wled")
        for surface in ("health", "effect-list", "current"):
            _call(adapter, "refresh", surface)
        initial = adapter._waiter_sequence
        futures = {}
        with adapter._admission:
            adapter._transport_busy = True  # held synthetic transport permit
        with ThreadPoolExecutor(max_workers=5) as pool:
            try:
                for index, (name, method, args) in enumerate((
                        ("old-effect", "play_effect", ("wled:0", PlaySettings())),
                        ("old-look", "set_power", (True,)),
                        ("latest-look", "set_power", (False,)),
                        ("latest-effect", "play_effect", ("wled:0", PlaySettings()))), 1):
                    futures[name] = pool.submit(_call, adapter, method, *args)
                    with adapter._admission:
                        self.assertTrue(adapter._admission.wait_for(
                            lambda: adapter._waiter_sequence >= initial + index, timeout=5))
            finally:
                with adapter._admission:
                    adapter._transport_busy = False
                    adapter._admission.notify_all()
            results = {name: future.result(timeout=5) for name, future in futures.items()}
        for name in ("old-effect", "old-look"):
            self.assertEqual((results[name].outcome, results[name].error), ("not-sent", "deadline-exceeded"))
        self.assertEqual([results[name].outcome for name in ("latest-look", "latest-effect")], ["accepted", "accepted"])
        self.assertEqual([e.operation for e in adapter.events if e.operation != "read"], ["off", "effect"])

    def setUp(self):
        self.adapter = make_memory_adapter("wled")
        _call(self.adapter, 'refresh', "health")
        _call(self.adapter, 'refresh', "layout")

    def frame(self, adapter=None):
        adapter = adapter or self.adapter
        layout = adapter.read_layout()
        points = ([p["id"] for p in layout.path["points"]] if adapter.route == "direct"
                  else [f"entity:{i}" for i in range(len(adapter.ha._entities))])
        return ColourFrame(.125, PlaySettings(), tuple(Sample(p, dict(ct=370)) for p in points), layout.revision)

    def quarantine(self):
        self.adapter.queue_dispatch("uncertain")
        result = _call(self.adapter, 'apply_colours', self.frame())
        self.assertEqual(result.outcome, "uncertain")
        return result.quarantine_epoch

    def test_only_a_complete_current_receipt_can_be_remapped(self):
        self.assertRefused("bad-request", lambda: _call(self.adapter, 'publish_frame', {}))
        original = _call(self.adapter, 'apply_colours', self.frame()).frame
        mapped = deepcopy(original)
        mapped["sent"]["program"] = "reference-scene"
        self.assertRefused("bad-request", lambda: _call(self.adapter, 'publish_frame', mapped))
        sent = {k: v for k, v in mapped["sent"].items() if k != "frame"}
        mapped["sent"]["frame"] = revision(dict(sent=sent, samples=mapped["samples"]))
        before = list(self.adapter.events)
        result = _call(self.adapter, 'publish_frame', mapped)
        self.assertEqual((result.outcome, result.frame), ("accepted", mapped))
        self.assertEqual(self.adapter.events, before)
        mapped["samples"].clear()
        self.assertTrue(self.adapter.read_frame()["frame"]["samples"])
        self.adapter.clear_frame()
        self.assertRefused("bad-request", lambda: _call(self.adapter, 'publish_frame', result.frame))

    def test_rejection_preserves_receipt_partial_and_uncertain_never_publish(self):
        frame = self.frame()
        original = _call(self.adapter, 'apply_colours', frame).frame
        self.adapter.queue_dispatch("definitely-rejected")
        result = _call(self.adapter, 'apply_colours', frame)
        self.assertEqual(result.outcome, "definitely-rejected")
        self.assertEqual(self.adapter.read_frame()["frame"], original)
        self.adapter.queue_dispatch("known-partial", components=("accepted", "definitely-rejected"))
        result = _call(self.adapter, 'apply_colours', frame)
        self.assertEqual((result.outcome, result.cancelled, result.frame), ("known-partial", True, None))
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertIsNone(self.adapter.snapshot().quarantine)
        self.quarantine()
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_ordered_recovery_off_acknowledges_without_clearing_epoch(self):
        adapter = make_memory_adapter("wled", ordered_recovery=True)
        _call(adapter, 'refresh', "health")
        adapter.queue_dispatch("uncertain")
        result = _call(adapter, 'set_power', True)
        epoch = result.quarantine_epoch
        # This opts into only the fake's synchronous ordered off barrier.
        self.assertRefused("ambiguous-command", lambda: _call(adapter, 'set_power', True, stop=True))
        result = _call(adapter, 'set_power', False, stop=True)
        self.assertEqual((result.outcome, result.cancelled, result.quarantine_epoch), ("accepted", True, epoch))
        self.assertTrue(adapter.observe().ambiguous)
        result = _call(adapter, 'reconcile', epoch=epoch)
        self.assertIsNone(result.quarantine_epoch)
        snapshot = adapter.snapshot()
        self.assertFalse(snapshot.reconciliation.state["on"])
        self.assertIsNone(adapter.read_frame()["frame"])

    def test_reconciliation_requires_order_coverage_provenance_and_current_epoch(self):
        epoch = self.quarantine()
        self.assertRefused("bad-request", lambda: _call(self.adapter, 'reconcile', epoch=True))
        for flag in ("ordered", "control_complete", "ownership_complete", "device_derived"):
            self.adapter._reconciliation_flags[flag] = False
            _call(self.adapter, 'reconcile', epoch=epoch)
            self.assertEqual(self.adapter.snapshot().quarantine.epoch, epoch)
            self.adapter._reconciliation_flags[flag] = True
        self.adapter._reconciliation_flags["device_derived"] = "optimistic"
        _call(self.adapter, 'reconcile', epoch=epoch)
        self.assertEqual(self.adapter.snapshot().quarantine.epoch, epoch)
        self.adapter._reconciliation_flags["device_derived"] = True
        # A newer epoch retains outstanding uncertain dispatch accounting.
        old = self.adapter.snapshot().quarantine
        self.adapter.fault(ambiguous=True)
        newer = self.adapter.snapshot().quarantine
        self.assertGreater(newer.epoch, epoch)
        self.assertEqual(newer.dispatches[:-1], old.dispatches)
        self.assertRefused("ambiguous-command", lambda: _call(self.adapter, 'reconcile', epoch=epoch))
        self.assertEqual(self.adapter.snapshot().quarantine, newer)
        self.adapter.clock.advance(901)
        self.assertEqual(self.adapter.truth().state, "offline")
        self.adapter._actual_state["on"] = False  # observed result can differ from intent
        _call(self.adapter, 'reconcile', epoch=newer.epoch)  # independent of ready/running
        snapshot = self.adapter.snapshot()
        self.assertIsNone(snapshot.quarantine)
        self.assertEqual(snapshot.reconciliation.epoch, newer.epoch)
        self.assertFalse(snapshot.reconciliation.state["on"])
        snapshot.reconciliation.state.clear()
        self.assertTrue(self.adapter.snapshot().reconciliation.state)

    def test_failed_or_locally_refused_observation_never_creates_uncertainty(self):
        before = self.adapter.snapshot()
        events = list(self.adapter.events)
        context = DispatchContext(self.adapter.clock().mono, lambda: True)
        self.assertRefused("deadline-exceeded", lambda: self.adapter.refresh("layout", context=context))
        self.assertEqual(self.adapter.snapshot(), before)
        self.assertEqual(self.adapter.events, events)
        self.assertEqual(self.adapter.read_layout().status, "ready")
        self.adapter.fault(offline=True)
        _call(self.adapter, 'refresh', "layout")
        self.assertEqual(self.adapter.read_layout().reason, "device-unreachable")
        self.assertIsNone(self.adapter.snapshot().quarantine)
        self.adapter.fault()
        self.assertIsNone(self.adapter.snapshot().quarantine)

    def test_route_preferences_preserve_caches_and_quarantine_scope(self):
        layout = self.adapter.read_layout()
        generation = self.adapter.snapshot().generation
        events = list(self.adapter.events)
        result = self.adapter.configure_connection(mode="direct", fallback=True)
        self.assertEqual((result.outcome, result.cancelled), ("accepted", False))
        self.assertEqual(self.adapter.snapshot().generation, generation)
        self.assertEqual(self.adapter.read_layout(), layout)
        epoch = self.quarantine()
        scope = self.adapter.snapshot().quarantine
        result = self.adapter.configure_connection(mode="home-assistant", fallback=True)
        self.assertEqual((result.outcome, result.cancelled, result.quarantine_epoch), ("accepted", True, epoch))
        self.assertEqual(self.adapter.snapshot().quarantine, scope)
        self.adapter.configure_connection(mode="direct", fallback=False)
        self.assertEqual(self.adapter.read_layout(), layout)
        self.assertEqual(self.adapter.events, events)
        self.assertRefused("bad-request", lambda: self.adapter.configure_connection(mode="invalid", fallback=False))

    def test_independent_lights_do_not_share_quarantine(self):
        other = make_memory_adapter("wled", light="reference-other")
        _call(other, 'refresh', "health")
        self.quarantine()
        self.assertEqual(_call(other, 'set_power', False).outcome, "accepted")
        self.assertIsNone(other.snapshot().quarantine)

    def test_stop_cancels_before_sync_and_deadline_refusals_but_not_listed(self):
        self.quarantine()
        self.adapter.fault(external_sync=True)
        result = _call(self.adapter, 'set_power', False, stop=True)
        self.assertEqual((result.error, result.cancelled), ("syncing", True))
        self.adapter.fault(guard_known=False)
        self.assertEqual(_call(self.adapter, 'set_power', False, stop=True).error, "sync-unknown")
        before = self.adapter.snapshot().generation
        self.assertEqual(self.adapter.set_power(False, stop=True).error, "deadline-exceeded")
        self.assertGreater(self.adapter.snapshot().generation, before)
        listed = make_memory_adapter("wled", listed_only=True)
        before = listed.snapshot()
        self.assertEqual(_call(listed, 'set_power', False, stop=True).error, "listed-only")
        self.assertEqual(listed.snapshot(), before)

    def test_late_acceptance_is_accounted_and_never_publishes(self):
        adapter = make_memory_adapter("wled", mode="home-assistant")
        _call(adapter, 'refresh', "health")
        call = adapter.ha.call
        def late(service, fields):
            result = call(service, fields)
            adapter.clock.advance(3)
            return result
        adapter.ha.call = late
        result = _call(adapter, 'apply_colours', self.frame(adapter))
        self.assertEqual((result.outcome, result.error, result.cancelled, result.components),
                         ("accepted", "deadline-exceeded", True, ("accepted",)))
        self.assertIsNone(result.frame)
        self.assertIsNone(adapter.read_frame()["frame"])
        self.assertIsNone(adapter.snapshot().quarantine)

    def test_expiry_between_batch_components_is_known_partial(self):
        adapter = make_memory_adapter("pendant", mode="home-assistant")
        _call(adapter, 'refresh', "health")
        call = adapter.ha.call
        def first_only(service, fields):
            result = call(service, fields)
            adapter.clock.advance(3)
            return result
        adapter.ha.call = first_only
        result = _call(adapter, 'apply_colours', self.frame(adapter))
        self.assertEqual((result.outcome, result.error, result.cancelled),
                         ("known-partial", "deadline-exceeded", True))
        self.assertEqual(result.components, ("accepted", "not-sent"))
        self.assertEqual(len(adapter.ha.calls), 1)
        self.assertIsNone(result.frame)
        self.assertIsNone(adapter.snapshot().quarantine)

    def test_unknown_client_failure_is_sanitized_and_quarantined(self):
        adapter = make_memory_adapter("wled", mode="home-assistant")
        _call(adapter, 'refresh', "health")
        def broken(*args):
            raise RuntimeError("synthetic untrusted transport detail")
        adapter.ha.call = broken
        result = _call(adapter, 'set_power', False)
        self.assertEqual((result.outcome, result.error), ("uncertain", "ambiguous-command"))
        self.assertNotIn("untrusted", repr(result))

    def test_inflight_io_releases_snapshot_lock_and_stop_fences_completion(self):
        adapter = make_memory_adapter("wled", mode="home-assistant")
        _call(adapter, 'refresh', "health")
        entered, release = Event(), Event()
        call = adapter.ha.call
        def held(service, fields):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("synthetic stalled fixture")
            return call(service, fields)
        adapter.ha.call = held
        with ThreadPoolExecutor(max_workers=2) as pool:
            output = pool.submit(_call, adapter, 'apply_colours', self.frame(adapter))
            try:
                self.assertTrue(entered.wait(5), "fixture never entered dispatch")
                def stop_and_snapshot():
                    snapshot = adapter.snapshot()
                    stop = _call(adapter, 'set_power', False, stop=True)
                    return snapshot, stop
                cancelled = Event()
                original_cancel = adapter._cancel_local
                def cancel():
                    original_cancel()
                    cancelled.set()
                adapter._cancel_local = cancel
                stopping = pool.submit(stop_and_snapshot)
                self.assertTrue(cancelled.wait(5))
                snapshot = adapter.snapshot()
                self.assertIsNone(snapshot.quarantine)
                release.set()
                snapshot, stop = stopping.result(timeout=5)
                self.assertEqual((stop.outcome, stop.error, stop.cancelled), ("accepted", None, True))
            finally:
                release.set()
            result = output.result(timeout=5)
        self.assertEqual((result.outcome, result.error, result.cancelled),
                         ("accepted", "deadline-exceeded", True))
        self.assertEqual([call.service for call in adapter.ha.calls], ["turn_on", "turn_off"])
        self.assertFalse(adapter._actual_state["on"])
        self.assertIsNone(adapter.read_frame()["frame"])

    def test_late_uncertainty_retains_dispatched_route_after_preference_change(self):
        adapter = make_memory_adapter("wled", mode="home-assistant")
        _call(adapter, 'refresh', "health")
        def changed_route(*args):
            adapter.configure_connection(mode="direct", fallback=False)
            raise RuntimeError("synthetic uncertain old-route reply")
        adapter.ha.call = changed_route
        result = _call(adapter, 'set_power', False)
        self.assertEqual(result.outcome, "uncertain")
        self.assertEqual(adapter.config.mode, "direct")
        self.assertEqual(adapter.snapshot().quarantine.route, "home-assistant")

    def test_reconciliation_requires_valid_authority_and_guard(self):
        adapter = make_memory_adapter("wled", mode="home-assistant")
        _call(adapter, 'refresh', "health")
        adapter.queue_dispatch("uncertain")
        epoch = _call(adapter, 'set_power', False).quarantine_epoch
        adapter.fault(guard_known=False)
        self.assertRefused("sync-unknown", lambda: _call(adapter, 'reconcile', epoch=epoch))
        adapter.fault(unauthorized=True)
        self.assertRefused("needs-secret", lambda: _call(adapter, 'reconcile', epoch=epoch))
        self.assertEqual(adapter.snapshot().quarantine.epoch, epoch)

    def test_invalid_result_combinations_are_rejected(self):
        for kwargs in (dict(outcome="uncertain", error="ambiguous-command"),
                       dict(outcome="uncertain", error="ambiguous-command", quarantine_epoch=1, cancelled=False),
                       dict(outcome="not-sent", error="stale"),
                       dict(outcome="not-sent", error="persistence-failed"),
                       dict(outcome="not-sent", error="device-unreachable", components=("accepted",)),
                       dict(outcome="definitely-rejected", error="device-unreachable", frame={}),
                       dict(outcome="accepted", components=("uncertain",)),
                       dict(outcome="known-partial", error="device-unreachable")):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                DispatchResult(**kwargs)

    def test_wire_time_rounding_is_shared_with_frame_hash(self):
        from service.adapters.base import public_times
        self.adapter.clock.wall = 1000.12345
        frame = _call(self.adapter, 'apply_colours', self.frame()).frame
        wire = public_times(frame)
        self.assertEqual(wire["sent"]["at"], 1000.1234)
        digest = wire["sent"].pop("frame")
        self.assertEqual(digest, revision(wire))

    def test_nanoleaf_sources_orientation_and_unverified_default(self):
        adapter = make_memory_adapter("nanoleaf")
        _call(adapter, 'refresh', "health")
        _call(adapter, 'refresh', "layout")
        geometry = adapter.read_layout().geometry
        self.assertEqual([(p["side_source"], p["side_length"]) for p in geometry["panels"]],
                         [("device", 100), ("nominal", 100), ("placeholder", 1)])
        self.assertEqual(geometry["panels"][-1]["shape"], "accessory")
        adapter.temporary_display_verified = False
        before = list(adapter.events)
        self.assertRefused("unsupported", lambda: _call(adapter, 'set_power', True, stop=True))
        self.assertEqual(adapter.events, before)
        adapter.temporary_display_verified = True
        adapter._layout = replace(adapter._layout, geometry=dict(geometry, global_orientation=45))
        self.assertEqual(adapter.read_layout().reason, "orientation-unconfirmed")
        self.assertFalse(adapter.capabilities().spatial)
        geometry["panels"][-1]["shape"] = "unknown"
        adapter._layout = replace(adapter._layout, geometry=geometry)
        self.assertEqual(adapter.read_layout().geometry["panels"][-1]["shape"], "unknown")
        self.assertFalse(adapter.capabilities().spatial)

    def test_connection_precheck_and_public_sky_verification(self):
        adapter = make_memory_adapter("lametric-sky", direct_authorized=False, verified_direct=False)
        self.assertFalse(adapter.verified_direct)
        self.assertFalse(adapter.observe().direct_paired)
        before = adapter.snapshot(), adapter.config
        self.assertEqual(adapter.connection_refusal(mode="direct", fallback=False), "unsupported")
        self.assertEqual((adapter.snapshot(), adapter.config), before)
        verified = make_memory_adapter("lametric-sky", mode="direct", verified_direct=True)
        self.assertTrue(verified.verified_direct)
        self.assertIsNone(verified.connection_refusal(mode="direct", fallback=False))
        self.assertEqual(verified.configure_connection(mode="direct", fallback=False).outcome, "accepted")

    def test_every_nonzero_nanoleaf_rotation_needs_device_confirmation(self):
        adapter = make_memory_adapter("nanoleaf")
        for surface in ("health", "layout"):
            _call(adapter, "refresh", surface)
        geometry = adapter._layout.geometry
        for angle in (45, 90, 180, 270):
            with self.subTest(angle=angle):
                adapter.orientation_confirmed = False
                adapter._layout = replace(adapter._layout, geometry=dict(geometry, global_orientation=angle))
                layout = adapter.read_layout()
                self.assertEqual((layout.status, layout.reason, layout.observed_at, layout.revision, layout.geometry, layout.path),
                                 ("unavailable", "orientation-unconfirmed", None, None, None, None))
                self.assertFalse(adapter.capabilities().spatial)
                adapter.orientation_confirmed = True
                self.assertEqual(adapter.read_layout().status, "ready")
                self.assertTrue(adapter.capabilities().spatial)
        adapter.orientation_confirmed = False
        adapter._layout = replace(adapter._layout, geometry=dict(geometry, global_orientation=0))
        self.assertEqual(adapter.read_layout().status, "ready")

    def test_ha_subscribe_entities_snapshot_compressed_deltas_and_reconnect(self):
        entity, guard = "light.reference_a", "binary_sensor.reference_guard"
        ha = FakeHACore((entity,), guard)
        received = []
        subscription = ha.subscribe([entity, guard], lambda entity, state: received.append((entity, state)))
        self.assertTrue(subscription.acknowledged and subscription.ready)
        self.assertEqual(ha._ws_requests[-1], dict(id=1, type="subscribe_entities", entity_ids=[entity, guard]))
        self.assertEqual(len(received), 2)
        ha.emit(entity, dict(state="off", effect_list=["Other"], brightness=12))
        self.assertEqual(received[-1], (entity, dict(state="off", effect_list=["Other"], brightness=12)))
        self.assertNotIn("effect", subscription.states[entity]["a"])
        ha.emit(guard, dict(state="on"))
        self.assertEqual(received[-1], (guard, dict(state="on")))
        before = deepcopy(subscription.states)
        subscription.receive(dict(id=1, type="event", event={"a": {"light.other": {"s": "on", "a": {}}},
            "c": {"light.other": {"+": {"s": "off"}}}, "r": ["light.other"]}))
        self.assertEqual(subscription.states, before)
        ha.emit(entity, None)
        self.assertFalse(subscription.ready)
        self.assertEqual(received[-1], (entity, None))
        ha.emit(entity, dict(state="on", effect=None, effect_list=["Reference"]))
        self.assertTrue(subscription.ready)
        ha.disconnect()
        self.assertFalse(subscription.ready or subscription.acknowledged)
        self.assertEqual(subscription.states, {})
        count = len(received)
        ha.emit(entity, dict(state="off"))
        self.assertEqual(len(received), count)
        fresh = ha.subscribe([entity, guard], lambda *args: received.append(args))
        self.assertTrue(fresh.ready)
        self.assertEqual(ha._ws_requests[-1]["id"], 2)
        self.assertEqual(fresh.states[entity]["s"], "off")
        fresh()
        self.assertFalse(fresh.ready)

    def test_ha_subscription_missing_ack_entities_or_permissions_fails_closed(self):
        from service.adapters.memory import HAEntitySubscription
        entity = "light.reference_a"
        for entities in (None, [], ["*"], [entity, entity], ["light.other"]):
            with self.subTest(entities=entities):
                ha = FakeHACore((entity,))
                self.assertRefused("bad-request", lambda: ha.websocket(dict(id=1, type="subscribe_entities", entity_ids=entities), lambda message: None))
                self.assertEqual(ha._ws_requests, [])
        ha = FakeHACore((entity,))
        self.assertRefused("unsupported", lambda: ha.websocket(dict(id=1, type="subscribe_events", event_type="state_changed"), lambda message: None))
        for failure in ("ack", "missing", "permission"):
            with self.subTest(failure=failure):
                ha = FakeHACore((entity,))
                if failure == "ack":
                    ha.subscription_authorized = False
                elif failure == "missing":
                    ha._states.clear()
                else:
                    ha.denied_entities.add(entity)
                received = []
                self.assertRefused("needs-secret" if failure == "ack" else "device-unreachable",
                    lambda: ha.subscribe([entity], lambda *args: received.append(args)))
                self.assertEqual(received, [])
                self.assertEqual(ha._subscriptions, [])
        subscription = HAEntitySubscription([entity], lambda *args: None)
        self.assertRefused("device-unreachable", lambda: subscription.receive(dict(id=1, type="event", event={"a": {entity: {"s": "on", "a": {}}}})))
        self.assertFalse(subscription.ready)
        self.assertRefused("device-unreachable", lambda: subscription.receive(dict(id=2, type="result", success=True, result=None)))
        self.assertFalse(subscription.acknowledged)

    def test_late_reply_reclassifies_without_clearing_or_publishing(self):
        self.adapter.queue_dispatch("uncertain", draining=True)
        epoch = _call(self.adapter, 'apply_colours', self.frame()).quarantine_epoch
        before = self.adapter.snapshot()
        record, = before.dispatches
        self.assertTrue(record.draining)
        self.assertRefused("deadline-exceeded", lambda: _call(self.adapter, 'refresh', "health"))
        self.assertEqual(self.adapter.snapshot(), before)
        result = self.adapter.late_reply(epoch=epoch, ordinal=record.ordinal, outcome="accepted")
        self.assertIsNone(result.error)
        after = self.adapter.snapshot()
        self.assertEqual(after.quarantine, before.quarantine)
        record, = after.dispatches
        self.assertEqual((record.outcome, record.late_reply, record.draining), ("accepted", True, False))
        self.assertFalse(record.cleared_by_relaxation)
        self.assertIsNone(self.adapter.read_frame()["frame"])
        _call(self.adapter, 'reconcile', epoch=epoch)
        self.assertFalse(self.adapter.snapshot().reconciliation.cleared_by_relaxation)

    def test_shared_reconciliation_predicate_refuses_a_different_epoch(self):
        epoch = self.quarantine()
        quarantine = self.adapter.snapshot().quarantine
        _call(self.adapter, 'reconcile', epoch=epoch)
        evidence = self.adapter.snapshot().reconciliation
        self.assertTrue(evidence.qualifies(quarantine))
        self.assertFalse(replace(evidence, epoch=epoch + 1).qualifies(quarantine))

    def test_controller_fence_is_rechecked_after_write(self):
        current = [True]
        original = self.adapter._before_write
        def write(*args, **kwargs):
            original(*args, **kwargs)
            current[0] = False
        self.adapter._before_write = write
        result = self.adapter.apply_colours(self.frame(), context=DispatchContext(3, lambda: current[0]))
        self.assertEqual((result.outcome, result.error, result.cancelled), ("accepted", "deadline-exceeded", True))
        self.assertIsNone(result.frame)
        self.assertIsNone(self.adapter.read_frame()["frame"])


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
            _call(light.adapter, 'refresh', "layout")
            _call(light.adapter, 'refresh', "health")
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
