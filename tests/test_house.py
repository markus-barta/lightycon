"""Deterministic house/target acceptance; no controller import or network I/O."""

from copy import deepcopy
from dataclasses import replace
import json
from threading import Event, Thread
import unittest
from unittest.mock import patch

from service.adapters.base import DispatchContext, AdapterConfig, AdapterError, Layout, canonical_bytes
from service.adapters.memory import ManualClock, MemoryAdapter
from service.house import (
    DispatchDecision, GuardObservation, House, LibraryView, MAX_REVISION, Playback, request, stage_targets,
    targets_payload, validate_recipe, validate_target,
)
from service.lights import DeviceRef, LightConfig, LightRegistry
from service.layout_overlay import compose_layout, stage_layout_write


def recipe(**changes):
    return dict(dict(kind="moving", colours=[dict(hue=0, sat=100, position=0),
                                            dict(hue=180, sat=100, position=.5)],
                     tempo=48, bri=80, transition=100, plays="loop", direction="forward"), **changes)


def settings(light):
    return dict(light=light, program="rainbow", round=100, brightness=30, offset=90,
                duration=2, end="default", transition=20, plays="pingpong", direction="reverse")


def config(light, number, *, adapter="wled", listed=False, mode="direct"):
    kind = {"pendant": "pendant", "hue": "hue-area", "wled": "wled"}.get(adapter, "effects")
    refs = (DeviceRef("mac", f"02:00:00:00:00:{number:02x}"),)
    if adapter == "pendant":
        refs += (DeviceRef("mac", "02:00:00:00:01:00"),)
    return LightConfig(AdapterConfig(light, adapter, mode=mode, listed_only=listed, house_enabled=True),
                       "Reference", kind, refs, (light,))


class ErrorCase(unittest.TestCase):
    def refused(self, word, action):
        with self.assertRaises(AdapterError) as caught:
            action()
        self.assertEqual(caught.exception.body(), {"error": word})
        self.assertEqual(str(caught.exception), word)


class TargetTests(ErrorCase):
    def setUp(self):
        self.library = LibraryView(7, False, {"rainbow": recipe(), "hidden": recipe()},
                                   frozenset(("rainbow",)),
                                   {"rainbow": {"pendant": {"source": "self"},
                                                "retired": {"source": "effect", "effect": "wled:1"}},
                                    "hidden": {"pendant": {"source": "self"}}}, {})
        self.configured = {"pendant", "strip", "listed"}

    def patch(self, **changes):
        body = dict(contract_version=3, expect=7, id="rainbow", light="strip", target={"source": "self"})
        body.update(changes)
        return stage_targets(body, self.library, self.configured, patch=True)

    def test_patch_is_staged_and_detail_is_committed_detached_and_reads_hidden(self):
        pending = replace(self.library, pending=True)
        plan = self.patch()
        self.assertEqual(plan.base_revision, 7)
        self.assertIn("strip", plan.targets)
        detail = targets_payload(pending, "rainbow")
        self.assertEqual(set(detail), {"contract_version", "library_revision", "library_pending", "id", "targets"})
        self.assertTrue(detail["library_pending"])
        self.assertNotIn("strip", detail["targets"])
        detail["targets"].clear()
        self.assertTrue(self.library.targets["rainbow"])
        self.assertEqual(targets_payload(self.library, "hidden")["targets"], {"pendant": {"source": "self"}})
        self.refused("bad-request", lambda: targets_payload(self.library, "unknown"))

    def test_orphans_preserved_or_removed_but_never_added_or_changed(self):
        self.assertIn("retired", self.patch().targets)
        self.assertEqual(self.patch(light="retired", target=None).removed, ("retired",))
        self.patch(light="retired", target={"source": "effect", "effect": "wled:1"})
        self.refused("bad-request", lambda: self.patch(light="retired", target={"source": "self"}))
        self.refused("bad-request", lambda: self.patch(light="unknown", target=None))
        body = dict(contract_version=3, id="rainbow", targets={"pendant": {"source": "self"}})
        plan = stage_targets(body, self.library, self.configured)
        self.assertEqual(plan.removed, ("retired",))
        body["targets"]["unknown"] = {"source": "self"}
        self.refused("bad-request", lambda: stage_targets(body, self.library, self.configured))

    def test_pendant_is_mandatory_immutable_and_listed_map_is_library_only(self):
        for value in (None, {"source": "effect", "effect": "wled:0"}):
            self.refused("bad-request", lambda: self.patch(light="pendant", target=value))
        self.assertEqual(self.patch(light="listed").targets["listed"], {"source": "self"})
        self.patch(light="strip", target=None)  # configured missing-map no-op is legal

    def test_map_cardinality_and_maximum_patch(self):
        maximum = recipe(colours=[dict(hue=720, sat=100, position=i / 10) for i in range(8)],
                         tempo=3600, bri=100, transition=100, direction="reverse", plays="pingpong")
        target = dict(source="colours", **maximum)
        plan = self.patch(target=target)
        self.assertEqual(plan.targets["strip"], target)
        effect = "nanoleaf:" + "f" * 64
        self.patch(target=dict(source="effect", effect=effect))
        many = {"pendant": {"source": "self"}, **{f"light-{i}": {"source": "self"} for i in range(16)}}
        self.refused("bad-request", lambda: stage_targets(dict(contract_version=3, id="rainbow", targets=many),
                                                          self.library, set(many)))

    def test_full_request_byte_bound_and_revision_fence(self):
        self.refused("stale", lambda: self.patch(expect=6))
        self.refused("size-limit", lambda: stage_targets(b" " * 1025, self.library, self.configured, patch=True))
        raw = json.dumps(dict(contract_version=3, id="rainbow", light="strip", target=None)).encode()
        stage_targets(raw + b" " * (1024 - len(raw)), self.library, self.configured, patch=True)
        self.refused("size-limit", lambda: stage_targets(raw + b" " * (1025 - len(raw)),
                                                       self.library, self.configured, patch=True))
        self.refused("bad-request", lambda: stage_targets(dict(contract_version=3, id="rainbow", targets={}),
                    replace(self.library, revision=MAX_REVISION), self.configured))

    def test_closed_recipes_and_target_variants(self):
        validate_recipe(recipe())
        still = recipe(kind="still", colours=[{"ct": 370}, {"hue": 720, "sat": 0}],
                       tempo=None, transition=0)
        validate_recipe(still)
        for value in (dict(still, tempo=48), dict(still, direction="reverse"), dict(still, plays="pingpong"),
                      recipe(colours=[dict(hue=0, sat=100, position=0), dict(hue=0, sat=100, position=1)]),
                      recipe(tempo=True), recipe(bri=0), recipe(colours=[{"ct": 370, "position": 0}]*2),
                      recipe(colours=[dict(hue=.00001, sat=0, position=0), dict(ct=370, position=.5)]),
                      dict(recipe(), name="Invalid")):
            with self.subTest(value=value):
                self.refused("bad-request", lambda: validate_recipe(value))
        for target in ({"source": "self", "name": "Invalid"}, {"source": "effect", "effect": "wled:00"},
                       {"source": "effect", "effect": "wled:65536"},
                       {"source": "effect", "effect": {"id": "wled:0", "name": "Invalid"}},
                       dict(source="colours", **dict(recipe(), name="Invalid"))):
            self.refused("bad-request", lambda: validate_target(target))

    def test_raw_boundary_rejects_duplicate_nested_keys_surrogates_wrong_versions_and_numbers(self):
        for raw in (b'{"contract_version":3,"id":"a","id":"b"}',
                    b'{"contract_version":3,"target":{"source":"self","source":"self"}}',
                    b'{"contract_version":3,"target":"\\ud800"}',
                    b'{"contract_version":3,"expect":1e0}',
                    b'{"contract_version":3,"expect":NaN}'):
            self.refused("bad-request", lambda: request(raw, (), ("id", "target", "expect")))
        for version in (None, "3", True, 3.0, 2, 4):
            self.refused("bad-request", lambda: self.patch(contract_version=version))
        for expect in (True, 7.0, -1, MAX_REVISION + 1):
            self.refused("bad-request", lambda: self.patch(expect=expect))
        self.refused("bad-request", lambda: self.patch(extra=True))


class HouseTests(ErrorCase):
    def setUp(self):
        self.clock = ManualClock()
        configs = (config("strip", 3), config("pendant", 1, adapter="pendant"),
                   config("listed", 4, listed=True), config("panels", 2, adapter="nanoleaf"))
        self.registry = LightRegistry(configs, lambda cfg: MemoryAdapter(cfg, clock=self.clock))
        self.playbacks = {entry.config.adapter.light: Playback(settings(entry.config.adapter.light))
                          for entry in self.registry}
        self.playbacks["pendant"].phase = .375
        self.playbacks["panels"].phase = .125
        self.maps = {key: {"source": "self"} for key in self.playbacks}
        self.library = LibraryView(7, False, {"rainbow": recipe(), "other": recipe(tempo=60)},
                                   frozenset(("rainbow", "other")),
                                   {"rainbow": self.maps, "other": deepcopy(self.maps)},
                                   {key: True for key in self.playbacks})
        self.house = House(self.registry, self.playbacks, lambda: self.library, clock=self.clock,
                           run_id=lambda: f"{getattr(self, 'serial', 0) + 1:032x}")
        self.refresh()

    def refresh(self):
        for entry in self.registry:
            for surface in ("health", "layout", "effect-list", "current"):
                entry.adapter.refresh(surface, context=DispatchContext(entry.adapter.clock().mono + 2, lambda: True))
        # A synthetic background observation, never refreshed by a passive read.
        self.guards = {entry.config.adapter.light: GuardObservation(self.clock(), "direct")
                       for entry in self.registry}

    def snapshot_hook(self, callback):
        """Inject a snapshot-boundary race, with no transport reads or waits."""
        self.guards = {light: GuardObservation(self.clock(), "direct") for light in self.playbacks}
        check_guard = self.house._check_guard
        def snapshot(light, route, at):
            # Race injection also covers adapters without a required sync
            # guard; it must not make their production path need a reader.
            try:
                callback(light, None, None, at, at.mono + 2)
            except AdapterError:
                raise
            except Exception:
                raise AdapterError("internal") from None
            return check_guard(light, route, at)
        self.guard_hook = patch.object(self.house, "_check_guard", side_effect=snapshot)
        self.guard_hook.start()
        self.addCleanup(self.guard_hook.stop)

    def start(self, **changes):
        self.serial = getattr(self, "serial", 0) + 1
        body = dict(contract_version=3, program="rainbow", expect=self.library.revision)
        body.update(changes)
        return self.house.start(body, deadline=self.clock.mono + 3)

    def stop(self, **changes):
        body = dict(contract_version=3, look="default")
        body.update(changes)
        return self.house.stop(body, deadline=self.clock.mono + 3)

    def stage(self, light="strip", enabled=False, **changes):
        return self.house.stage_participation(dict(contract_version=3, light=light, enabled=enabled,
                                                   expect=self.library.revision, **changes),
                                               deadline=self.clock.mono + 3)

    def commit(self, edit):
        with self.house.lock:
            prepared = self.house.prepare_participation(edit, deadline=self.clock.mono + 3)
            self.library = replace(self.library, revision=self.library.revision + 1,
                                   participation=dict(self.library.participation, **{edit.light: edit.enabled}))
            return self.house.publish_participation(prepared, library=self.library)

    def hue_house(self, *, mode="direct"):
        from test_layout_overlay import device_layout
        self.registry = LightRegistry((config("pendant", 1, adapter="pendant"), config("area", 2, adapter="hue", mode=mode)),
                                      lambda cfg: MemoryAdapter(cfg, clock=self.clock))
        self.refresh()
        self.playbacks = {light: Playback(settings(light)) for light in ("pendant", "area")}
        self.library = replace(self.library,
                               targets={"rainbow": {"pendant": {"source": "self"}, "area": {"source": "self"}}},
                               participation=dict(pendant=False, area=True))
        layouts = {"area": device_layout()}
        self.house = House(self.registry, self.playbacks, lambda: self.library, clock=self.clock,
                           read_guard=lambda light, **kwargs: self.guards.get(light),
                           read_layout=lambda light, **kwargs: layouts[light] if light in layouts else
                           self.registry.get(light).adapter.read_layout(**kwargs))
        return layouts

    def test_empty_status_exact_no_run_and_stop_requires_look(self):
        status = self.house.status()
        self.assertEqual(status, dict(contract_version=3, library_revision=7, library_pending=False,
                                      running=False, run=None, program=None, started_at=None,
                                      run_library_revision=None, members=[]))
        self.refused("bad-request", lambda: self.house.stop(dict(contract_version=3), deadline=3))
        self.assertEqual([r["reason"] for r in self.stop().body["results"]],
                         ["not-member", "listed-only", "not-member", "not-member"])

    def test_start_order_phase_defaults_timers_and_no_device_commands(self):
        captures = [deepcopy(entry.adapter.events) for entry in self.registry]
        reply = self.start()
        self.assertEqual(reply.status, 200)
        self.assertEqual([r["light"] for r in reply.body["results"]], ["pendant", "listed", "panels", "strip"])
        self.assertEqual(reply.body["results"][1], dict(light="listed", outcome="skipped", reason="listed-only"))
        status = reply.body["status"]
        self.assertEqual([m["light"] for m in status["members"]], ["pendant", "panels", "strip"])
        self.assertEqual(status["run_library_revision"], 7)
        intents = self.house.take_intents()
        self.assertEqual(len(intents), 3)
        for intent in intents:
            self.assertEqual(intent.phase, .375)
            self.assertEqual(intent.settings["round"], 48)
            self.assertEqual(intent.settings["brightness"], 80)
            self.assertEqual((intent.settings["duration"], intent.settings["offset"], intent.settings["end"]),
                             (2, 90, "default"))
            self.assertTrue(self.house.dispatch_ready(intent, deadline=3))
            self.assertEqual(self.playbacks[intent.light].ends_at, 1120)
        self.assertEqual([entry.adapter.events for entry in self.registry], captures)
        self.assertFalse(self.playbacks["listed"].running)
        self.assertEqual(self.playbacks["listed"].generation, 0)

    def test_house_start_while_library_pending_uses_committed_targets_only(self):
        candidate = stage_targets(dict(contract_version=3, id="rainbow", light="strip",
                                       target=dict(source="colours", **recipe(bri=4))),
                                  self.library, self.playbacks, patch=True)
        self.library = replace(self.library, pending=True)
        reply = self.start()
        self.assertTrue(reply.body["status"]["library_pending"])
        self.assertEqual(self.playbacks["strip"].settings["brightness"], 80)
        self.assertEqual(candidate.targets["strip"]["bri"], 4)
        self.assertEqual(reply.body["status"]["run_library_revision"], 7)

    def test_exclude_opt_out_no_target_and_listed_policy_precedence(self):
        self.library.participation["pendant"] = False
        self.library.participation["listed"] = False
        self.maps.pop("panels")
        reply = self.start(exclude=["listed", "strip"])
        self.assertEqual(reply.status, 200)
        self.assertIsNone(reply.body["status"]["run"])
        self.assertEqual([r["reason"] for r in reply.body["results"]],
                         ["opt-out", "listed-only", "no-target", "excluded"])
        self.assertEqual(self.house.take_intents(), [])

    def test_partial_refusals_and_zero_accepted_409_preserves_run(self):
        self.registry.get("panels").adapter.fault(external_sync=True)
        reply = self.start()
        self.assertEqual(reply.status, 200)
        self.assertEqual(reply.body["results"][2]["reason"], "syncing")
        previous = self.house.status()
        self.registry.get("pendant").adapter.fault(offline=True)
        self.registry.get("strip").adapter.fault(offline=True)
        reply = self.start()
        self.assertEqual(reply.status, 409)
        self.assertEqual(reply.body["status"], previous)
        self.assertEqual(set(reply.body), {"contract_version", "status", "results"})

    def test_orphans_excluded_and_unknown_excludes_rejected_before_mutation(self):
        self.maps.update({"retired-z": {"source": "self"}, "retired-a": {"source": "self"}})
        self.refused("bad-request", lambda: self.start(exclude=["unknown"]))
        self.refused("bad-request", lambda: self.start(exclude=["strip", "strip"]))
        self.assertIsNone(self.house.run)
        results = self.start(exclude=["retired-z"]).body["results"]
        self.assertEqual(results[-2:], [dict(light="retired-a", outcome="refused", reason="unsupported"),
                                        dict(light="retired-z", outcome="skipped", reason="excluded")])

    def test_stale_and_hidden_program_never_replace_run_or_queue(self):
        self.start()
        before = self.house.status()
        intents = self.house.take_intents()
        self.refused("stale", lambda: self.start(expect=6))
        self.library = replace(self.library, visible=frozenset(("other",)))
        self.refused("bad-request", lambda: self.start())
        self.assertEqual(self.house.status(), before)
        self.assertEqual(self.house.take_intents(), [])
        self.assertEqual(len(intents), 3)

    def test_replacement_detaches_unaccepted_without_cleanup_and_resets_accepted(self):
        self.start()
        old = {intent.light: intent for intent in self.house.take_intents()}
        self.clock.advance(5)
        reply = self.start(program="other", exclude=["strip"])
        self.assertEqual(reply.status, 200)
        self.assertNotEqual(reply.body["status"]["run"], old["strip"].run)
        self.assertTrue(self.playbacks["strip"].running)
        self.assertEqual(self.playbacks["strip"].generation, old["strip"].generation)
        self.assertTrue(self.house.dispatch_ready(old["strip"], deadline=8))
        self.assertFalse(self.house.dispatch_ready(old["pendant"], deadline=8))
        self.assertEqual(self.playbacks["pendant"].started_at, 1005)
        self.assertEqual([m["light"] for m in self.house.status()["members"]], ["pendant", "panels"])
        self.assertTrue(all(intent.operation == "start" for intent in self.house.take_intents()))
        self.stop()
        self.assertTrue(self.playbacks["strip"].running)

    def test_no_pendant_accepted_uses_first_accepted_phase_and_own_rounds(self):
        self.maps["strip"] = dict(source="colours", **recipe(tempo=120))
        self.start(exclude=["pendant"])
        self.assertEqual(self.playbacks["panels"].phase, .125)
        self.assertEqual(self.playbacks["strip"].phase, .125)
        self.clock.advance(12)
        self.assertEqual(self.playbacks["strip"].phase_now(self.clock()), .225)
        self.assertEqual(self.playbacks["panels"].phase_now(self.clock()), .375)

    def test_effect_targets_use_root_defaults_and_keep_round_without_tempo(self):
        effect = self.registry.get("panels").adapter.read_effects().items[0].id
        self.maps["panels"] = dict(source="effect", effect=effect)
        self.library.roots["rainbow"] = recipe(kind="still", colours=[{"ct": 370}, {"ct": 427}], tempo=None,
                                                transition=0, bri=60)
        self.start()
        intent = next(i for i in self.house.take_intents() if i.light == "panels")
        self.assertEqual(intent.target, dict(source="effect", effect=effect))
        self.assertEqual(intent.settings["round"], 100)
        self.assertEqual(intent.settings["brightness"], 60)
        self.assertEqual(intent.settings["program"], "rainbow")

    def test_native_effect_uses_fresh_list_even_when_current_observation_is_stale(self):
        effect = self.registry.get("panels").adapter.read_effects().items[0].id
        self.maps["panels"] = dict(source="effect", effect=effect)
        self.clock.advance(31)
        for entry in self.registry:
            entry.adapter.refresh("health", context=DispatchContext(entry.adapter.clock().mono + 2, lambda: True))
        self.assertEqual(self.registry.get("panels").adapter.read_effects().status, "stale")
        reply = self.start(exclude=["pendant", "strip"])
        self.assertEqual(reply.body["results"][2]["outcome"], "accepted")
        self.clock.advance(870)
        for entry in self.registry:
            entry.adapter.refresh("health", context=DispatchContext(entry.adapter.clock().mono + 2, lambda: True))
        reply = self.start(exclude=["pendant", "strip"])
        self.assertEqual(reply.body["results"][2]["reason"], "cache-stale")

    def test_house_public_time_rounds_nearest_even_without_rounding_internal_clock(self):
        self.clock.wall = 1000.12345
        status = self.start().body["status"]
        self.assertEqual(status["started_at"], 1000.1234)
        self.assertEqual(self.playbacks["pendant"].started_at, 1000.12345)
        self.clock.wall = 1000.03125  # exact binary tie, nearest-even rounds down
        self.assertEqual(self.start().body["status"]["started_at"], 1000.0312)

    def test_cache_refusals_and_stop_does_not_depend_on_layout(self):
        self.start()
        self.clock.advance(901)
        for entry in self.registry:
            entry.adapter.refresh("health", context=DispatchContext(entry.adapter.clock().mono + 2, lambda: True))
        reply = self.start(exclude=["pendant"])
        self.assertEqual(reply.status, 409)
        self.assertEqual([r["reason"] for r in reply.body["results"]],
                         ["excluded", "listed-only", "cache-stale", "cache-stale"])
        self.assertEqual(self.stop(look="off").status, 200)
        self.assertFalse(self.house.status()["running"])

    def test_oversize_layout_becomes_house_size_limit(self):
        adapter = self.registry.get("strip").adapter
        adapter.read_layout = lambda **kwargs: Layout("unavailable", reason="size-limit")
        result = self.start().body["results"][-1]
        self.assertEqual(result, dict(light="strip", outcome="refused", reason="size-limit"))

    def test_single_light_detach_then_house_stop_leaves_independent_output(self):
        self.start()
        self.house.detach("strip")
        reply = self.stop(look="warm")
        self.assertEqual(reply.body["results"][-1]["reason"], "not-member")
        self.assertTrue(self.playbacks["strip"].running)
        self.assertFalse(reply.body["status"]["running"])
        self.assertEqual(reply.body["status"]["members"][-1]["state"], "detached")

    def test_stop_guard_failure_cancels_only_local_owned_work(self):
        self.start()
        intents = {i.light: i for i in self.house.take_intents()}
        self.registry.get("strip").adapter.fault(external_sync=True)
        reply = self.stop()
        self.assertEqual(reply.status, 200)
        self.assertEqual(reply.body["results"][-1]["reason"], "syncing")
        self.assertFalse(self.playbacks["strip"].running)
        self.assertFalse(self.house.dispatch_ready(intents["strip"], deadline=3))
        self.assertEqual([i.light for i in self.house.take_intents()], ["pendant", "panels"])

    def test_refused_queued_stop_look_is_fenced_and_never_resumes_on_recovery(self):
        self.start()
        self.house.take_intents()
        self.stop()
        look = next(i for i in self.house.take_intents() if i.light == "strip")
        self.assertEqual((look.power_brightness, look.power_transition), (200, 2))
        self.registry.get("strip").adapter.fault(external_sync=True)
        self.assertFalse(self.house.dispatch_ready(look, deadline=3))
        self.registry.get("strip").adapter.fault()
        self.assertFalse(self.house.dispatch_ready(look, deadline=3))
        self.assertFalse(self.playbacks["strip"].running)
        self.assertEqual(self.house.status()["members"][-1]["state"], "failed")

    def test_all_refused_stop_returns_house_409_and_keeps_history(self):
        self.start(exclude=["panels", "strip"])
        self.registry.get("pendant").adapter.fault(offline=True)
        reply = self.stop()
        self.assertEqual(reply.status, 409)
        self.assertFalse(reply.body["status"]["running"])
        self.assertIsNotNone(reply.body["status"]["run"])
        self.assertEqual(reply.body["status"]["members"][0]["state"], "failed")

    def test_member_failure_and_stale_callbacks_do_not_end_peers(self):
        self.start()
        intents = {i.light: i for i in self.house.take_intents()}
        self.house.failed(intents["strip"], "device-unreachable")
        self.assertTrue(self.playbacks["pendant"].running)
        self.assertFalse(self.playbacks["strip"].running)
        self.start()
        self.house.failed(intents["pendant"], "syncing")
        self.house.ended("pendant", intents["pendant"].generation, "foreign")
        self.assertTrue(self.playbacks["pendant"].running)

    def test_timers_and_foreign_end_keep_completed_metadata(self):
        self.start()
        intents = self.house.take_intents()
        for intent in intents:
            self.house.ended(intent.light, intent.generation, "timer" if intent.light != "strip" else "foreign")
        status = self.house.status()
        self.assertFalse(status["running"])
        self.assertIsNotNone(status["run"])
        self.assertEqual([m["reason"] for m in status["members"]], ["timer", "timer", "foreign"])

    def test_opt_out_uses_each_members_then_and_captured_chosen_colour(self):
        self.playbacks["strip"].settings["end"] = "off"
        self.playbacks["panels"].chosen_colour = {"hue": 42, "sat": 17}
        self.start()
        self.house.take_intents()
        edit = self.stage("strip")
        self.assertTrue(self.playbacks["strip"].running)
        self.assertEqual(self.house.take_intents(), [])
        self.commit(edit)
        first = self.house.take_intents()[0]
        self.assertEqual((first.look, first.colour), ("off", None))
        edit = self.stage("panels")
        self.playbacks["panels"].chosen_colour = {"ct": 427}
        self.commit(edit)
        second = self.house.take_intents()[0]
        self.assertEqual(second.look, "default")
        self.assertEqual(second.colour, {"hue": 42, "sat": 17})
        self.assertEqual(self.house.status()["members"][-1]["reason"], "opt-out")

    def test_unsafe_opt_out_and_failed_durability_preserve_participation_and_playback(self):
        self.start()
        self.house.take_intents()
        plan = self.stage()
        # A writer failure discards this staged plan: there is no publication.
        self.assertTrue(self.house.participation_current(plan))
        self.assertTrue(self.playbacks["strip"].running)
        self.assertTrue(self.library.participation["strip"])
        self.assertEqual(self.house.take_intents(), [])
        self.registry.get("strip").adapter.fault(external_sync=True)
        self.refused("syncing", self.stage)
        self.assertTrue(self.playbacks["strip"].running)
        self.assertTrue(self.library.participation["strip"])

    def test_postcommit_guard_race_cancels_local_frames_and_refuses_unsafe_look(self):
        self.start()
        old = next(i for i in self.house.take_intents() if i.light == "strip")
        edit = self.stage()
        self.registry.get("strip").adapter.fault(external_sync=True)
        result = self.commit(edit)
        self.assertTrue(result.committed)
        self.assertFalse(result.repair_required)
        self.assertFalse(self.library.participation["strip"])
        self.assertFalse(self.playbacks["strip"].running)
        self.assertFalse(self.house.dispatch_ready(old, deadline=3))
        self.assertEqual(self.house.take_intents(), [])

    def test_enable_joins_running_scene_immediately_at_current_phase_and_revision_stays_captured(self):
        self.library.participation["strip"] = False
        self.start()
        self.house.take_intents()
        self.clock.advance(6)
        edit = self.stage(enabled=True)
        self.assertFalse(self.playbacks["strip"].running)
        self.commit(edit)
        intent = self.house.take_intents()[0]
        self.assertEqual(intent.light, "strip")
        self.assertEqual(intent.phase, .5)
        self.assertEqual(intent.at.wall, 1006)
        self.assertEqual(self.playbacks["strip"].ends_at, 1126)
        self.assertEqual(self.house.status()["run_library_revision"], 7)

    def test_unsafe_join_refuses_without_enabling_and_missing_target_enables_without_join(self):
        self.library.participation["strip"] = False
        self.start()
        self.registry.get("strip").adapter.fault(offline=True)
        self.refused("device-unreachable", lambda: self.stage(enabled=True))
        self.assertFalse(self.library.participation["strip"])
        self.maps.pop("strip")
        edit = self.stage(enabled=True)
        self.house.take_intents()
        self.commit(edit)
        self.assertTrue(self.library.participation["strip"])
        self.assertFalse(self.playbacks["strip"].running)
        self.assertEqual(self.house.take_intents(), [])

    def test_idle_enable_and_independent_disable_never_start_or_stop(self):
        self.commit(self.stage(enabled=True))
        self.assertEqual(self.house.take_intents(), [])
        self.playbacks["strip"].running = True  # independent engine state
        self.commit(self.stage())
        self.assertTrue(self.playbacks["strip"].running)
        self.assertEqual(self.house.take_intents(), [])

    def test_listed_participation_is_always_refused_before_state_change(self):
        for enabled in (True, False):
            self.refused("listed-only", lambda: self.stage("listed", enabled))
        self.assertEqual(self.playbacks["listed"].generation, 0)

    def test_runtime_changes_during_pending_commit_never_revive_or_stop_new_independent_intent(self):
        self.start()
        edit = self.stage()
        self.house.detach("strip")
        self.playbacks["strip"].generation += 1
        self.assertFalse(self.house.participation_current(edit))
        self.commit(edit)
        self.assertTrue(self.playbacks["strip"].running)

    def test_target_removal_and_scene_hide_cancel_owned_only_and_never_look(self):
        self.start()
        self.house.take_intents()
        self.house.target_removed("rainbow", "strip")
        self.assertFalse(self.playbacks["strip"].running)
        self.house.detach("panels")
        self.house.scene_unavailable("rainbow")
        self.assertTrue(self.playbacks["panels"].running)
        self.assertFalse(self.playbacks["pendant"].running)
        self.assertIsNone(self.house.status()["run"])
        self.assertEqual(self.house.take_intents(), [])

    def test_changed_committed_snapshot_during_preflight_is_replanned_or_stale(self):
        calls = []
        def guard(*args):
            calls.append(args[0])
            if len(calls) == 1:
                self.library = replace(self.library, revision=8,
                                       participation=dict(self.library.participation, strip=False))
        self.snapshot_hook(guard)
        self.refused("stale", self.start)
        self.assertEqual(self.house.take_intents(), [])
        self.assertIsNone(self.house.run)
        self.library = replace(self.library, revision=7, participation=dict(self.library.participation, strip=True))
        calls.clear()
        body = dict(contract_version=3, program="rainbow")
        reply = self.house.start(body, deadline=3)
        self.assertEqual(reply.body["results"][-1]["reason"], "opt-out")
        self.assertEqual(reply.body["status"]["run_library_revision"], 8)

    def test_acceptance_recheck_catches_change_during_final_guard(self):
        calls = []
        def guard(*args):
            calls.append(args[0])
            if len(calls) == 4:  # second pass, first member
                self.library = replace(self.library, revision=8)
        self.snapshot_hook(guard)
        self.refused("stale", self.start)
        self.assertIsNone(self.house.run)
        self.assertEqual(self.house.take_intents(), [])

    def test_timers_start_after_bounded_guards_and_health_expiry_is_rechecked(self):
        self.snapshot_hook(lambda *args: self.clock.advance(.1))
        reply = self.start()
        self.assertAlmostEqual(self.playbacks["pendant"].started_at, 1000.6)
        self.assertEqual(reply.body["status"]["started_at"], 1000.6)
        # Health was successfully observed at monotonic 0. Guard time must not
        # permit accepting an observation that expired during the final checks.
        self.clock.advance(29.9 - self.clock.mono)
        self.assertAlmostEqual(self.clock.mono, 29.9)
        self.guards = {light: GuardObservation(self.clock(), "direct") for light in self.playbacks}
        reply = self.start()
        self.assertEqual(reply.status, 409)
        self.assertTrue(all(result["outcome"] != "accepted" for result in reply.body["results"]))

    def test_guard_race_is_per_light_refusal_and_route_changes_drop_queued_work(self):
        def guard(light, target, look, at, deadline):
            if light == "strip":
                raise AdapterError("syncing")
        self.snapshot_hook(guard)
        reply = self.start()
        self.assertEqual(reply.status, 200)
        self.assertEqual(reply.body["results"][-1]["reason"], "syncing")
        self.guard_hook.stop()
        intent = self.house.take_intents()[0]
        adapter = self.registry.get(intent.light).adapter
        adapter._obs = replace(adapter._obs, selected="home-assistant")
        self.assertFalse(self.house.dispatch_ready(intent, deadline=3))
        self.assertFalse(self.playbacks[intent.light].running)

    def test_guard_callback_failure_has_fixed_error_and_no_run_or_commands(self):
        self.hue_house()
        def guard(*args, **kwargs):
            raise RuntimeError("synthetic callback detail must stay private")
        self.house.read_guard = guard
        self.refused("internal", self.start)
        self.assertIsNone(self.house.run)
        self.assertEqual(self.house.take_intents(), [])

    def test_hue_requires_authoritative_guard_even_when_cached_truth_is_ready(self):
        registry = LightRegistry((config("pendant", 1, adapter="pendant"), config("area", 2, adapter="hue")),
                                 lambda cfg: MemoryAdapter(cfg, clock=self.clock))
        for entry in registry:
            entry.adapter.refresh("health", context=DispatchContext(entry.adapter.clock().mono + 2, lambda: True))
            entry.adapter.refresh("layout", context=DispatchContext(entry.adapter.clock().mono + 2, lambda: True))
        playback = {light: Playback(settings(light)) for light in ("pendant", "area")}
        library = replace(self.library, targets={"rainbow": {"pendant": {"source": "self"}, "area": {"source": "self"}}},
                          participation={"pendant": False, "area": True})
        self.refused("bad-request", lambda: House(registry, playback, lambda: library, clock=self.clock))
        house = House(registry, playback, lambda: library, clock=self.clock,
                      read_layout=lambda light, **kwargs: registry.get(light).adapter.read_layout(**kwargs))
        body = dict(contract_version=3, program="rainbow")
        reply = house.start(body, deadline=3)
        self.assertEqual(reply.status, 409)
        self.assertEqual(reply.body["results"][-1]["reason"], "sync-unknown")
        self.assertEqual(house.take_intents(), [])

    def test_deadline_and_closed_action_validation(self):
        self.refused("deadline-exceeded", lambda: self.house.start(dict(contract_version=3, program="rainbow"), deadline=0))
        self.refused("bad-request", lambda: self.start(exclude=[True]))
        self.refused("bad-request", lambda: self.stop(expect=7))
        self.refused("bad-request", lambda: self.stop(look="then"))
        self.refused("bad-request", lambda: self.stage(enabled=1))
        self.assertEqual(self.house.take_intents(), [])

    def test_house_start_keeps_last_end_like_single_light_start(self):
        previous = dict(at=999, reason="timer", look="off")
        self.playbacks["strip"].last_end = deepcopy(previous)
        self.start()
        self.assertEqual(self.playbacks["strip"].last_end, previous)

    def test_status_uses_committed_participation_even_while_pending(self):
        from test_adapter_interface import _playback
        self.library = replace(self.library, pending=True,
                               participation=dict(self.library.participation, strip=False))
        playbacks = {light: _playback(light, light == "pendant") for light in self.playbacks}
        entries = self.house.light_status(playbacks, at=self.clock())
        self.assertEqual({e["id"]: e["house_enabled"] for e in entries},
                         dict(pendant=True, listed=False, panels=True, strip=False))
        self.assertTrue(self.registry.get("strip").config.adapter.house_enabled)

    def test_joining_ascii_earlier_member_still_projects_status_order(self):
        self.library.participation["panels"] = False
        self.start()
        self.commit(self.stage("panels", True))
        self.assertEqual([m["light"] for m in self.house.status()["members"]], ["pendant", "panels", "strip"])

    def test_layout_size_limit_exception_is_mapped_to_house_result(self):
        def guard(light, *args):
            if light == "strip":
                raise AdapterError("layout-size-limit")
        self.snapshot_hook(guard)
        self.assertEqual(self.start().body["results"][-1],
                         dict(light="strip", outcome="refused", reason="size-limit"))

    def test_effective_layout_invalid_overlay_is_refused_and_valid_revision_is_pinned(self):
        from test_layout_overlay import device_layout
        registry = LightRegistry((config("pendant", 1, adapter="pendant"), config("area", 2, adapter="hue")),
                                 lambda cfg: MemoryAdapter(cfg, clock=self.clock))
        for entry in registry:
            entry.adapter.refresh("health", context=DispatchContext(entry.adapter.clock().mono + 2, lambda: True))
            entry.adapter.refresh("layout", context=DispatchContext(entry.adapter.clock().mono + 2, lambda: True))
        device = device_layout()
        overlay = stage_layout_write(dict(contract_version=3, light="area", base_revision=device.revision,
                                         points=[dict(point="channel:0", x=.3, y=.8)]),
                                     config=registry.get("area").config.adapter, library_revision=7, device=device).overlay
        effective = compose_layout(device, overlay)
        library = replace(self.library, targets={"rainbow": {"pendant": {"source": "self"}, "area": {"source": "self"}}},
                          participation=dict(pendant=False, area=True))
        playbacks = {light: Playback(settings(light)) for light in ("pendant", "area")}
        observed = GuardObservation(self.clock(), "direct")
        house = House(registry, playbacks, lambda: library, clock=self.clock, read_guard=lambda *args, **kwargs: observed,
                      read_layout=lambda light, **kwargs: effective if light == "area" else registry.get(light).adapter.read_layout(**kwargs))
        reply = house.start(dict(contract_version=3, program="rainbow"), deadline=3)
        self.assertEqual(reply.status, 200)
        intent = house.take_intents()[0]
        self.assertEqual(intent.layout_revision, effective.revision)
        self.assertNotEqual(intent.layout_revision, device.revision)
        self.assertTrue(house.dispatch_ready(intent, deadline=3))
        effective = compose_layout(device, dict(overlay, points=[dict(point="channel:0", x=.4, y=.8)]))
        self.assertEqual(effective.status, "ready")
        self.assertFalse(house.dispatch_ready(intent, deadline=3))
        replanned = house.take_intents()
        self.assertEqual(len(replanned), 1)
        self.assertEqual(replanned[0].layout_revision, effective.revision)
        self.assertTrue(house.dispatch_ready(replanned[0], deadline=3))
        house.start(dict(contract_version=3, program="rainbow"), deadline=3)
        intent = house.take_intents()[0]
        self.assertEqual(intent.layout_revision, effective.revision)
        overlay["base_geometry"] = "0" * 64
        effective = compose_layout(device, overlay)
        self.assertEqual(effective.reason, "invalid-layout")
        self.assertFalse(house.dispatch_ready(intent, deadline=3))
        self.assertEqual(house.status()["members"][-1], dict(light="area", state="failed", reason="unsupported"))
        reply = house.start(dict(contract_version=3, program="rainbow"), deadline=3)
        self.assertEqual(reply.body["results"][-1], dict(light="area", outcome="refused", reason="unsupported"))
        self.assertEqual(house.take_intents(), [])
        from test_adapter_interface import _playback
        entries = house.light_status({light: _playback(light, light == "pendant") for light in playbacks}, at=self.clock())
        self.assertEqual(entries[-1]["layout"]["reason"], "invalid-layout")
        self.assertFalse(entries[-1]["capabilities"]["spatial"])

    def test_unconfirmed_orientation_refuses_spatial_start_and_queued_member_as_unsupported(self):
        from test_adapter_interface import _playback
        for adapter in ("nanoleaf", "hue"):
            with self.subTest(adapter=adapter):
                self.setUp()
                if adapter == "hue":
                    layouts = self.hue_house()
                    light = "area"
                else:
                    light = "panels"
                self.start()
                intent = next(i for i in self.house.take_intents() if i.light == light)
                unavailable = Layout("unavailable", reason="orientation-unconfirmed")
                if adapter == "hue":
                    layouts[light] = unavailable
                else:
                    self.registry.get(light).adapter.read_layout = lambda **kwargs: unavailable
                self.assertFalse(self.house.dispatch_ready(intent, deadline=3))
                member = next(m for m in self.house.status()["members"] if m["light"] == light)
                self.assertEqual(member, dict(light=light, state="failed", reason="unsupported"))
                result = next(r for r in self.start().body["results"] if r["light"] == light)
                self.assertEqual(result, dict(light=light, outcome="refused", reason="unsupported"))
                entries = self.house.light_status({key: _playback(key, key == "pendant") for key in self.playbacks},
                                                  at=self.clock())
                entry = next(e for e in entries if e["id"] == light)
                self.assertEqual(entry["layout"], unavailable.summary())
                self.assertFalse(entry["capabilities"]["spatial"])

    def test_unconfirmed_orientation_keeps_native_effects_and_stop_looks_available(self):
        adapter = self.registry.get("panels").adapter
        adapter.read_layout = lambda **kwargs: Layout("unavailable", reason="orientation-unconfirmed")
        effect = adapter.read_effects().items[0].id
        self.maps["panels"] = dict(source="effect", effect=effect)
        reply = self.start()
        self.assertEqual(reply.body["results"][2]["outcome"], "accepted")
        effect_intent = next(i for i in self.house.take_intents() if i.light == "panels")
        self.assertTrue(self.house.dispatch_ready(effect_intent, deadline=3))
        self.assertEqual(self.stop().body["results"][2]["outcome"], "accepted")
        look = next(i for i in self.house.take_intents() if i.light == "panels")
        self.assertTrue(self.house.dispatch_ready(look, deadline=3))

    def test_moved_tv_point_replans_current_phase_without_restarting_run_or_timer(self):
        layouts = self.hue_house()
        self.start()
        old = self.house.take_intents()[0]
        playback = self.playbacks["area"]
        before = self.house.status()
        timer = playback.started_at, playback.ends_at
        self.clock.advance(6)
        self.refresh()
        phase = playback.phase_now(self.clock())
        device = layouts["area"]
        edit = stage_layout_write(dict(contract_version=3, light="area", base_revision=device.revision,
                                       points=[dict(point="channel:0", x=.3, y=.8)]),
                                  config=self.registry.get("area").config.adapter, library_revision=7, device=device)
        layouts["area"] = edit.layout
        captures = [deepcopy(entry.adapter.events) for entry in self.registry]
        self.assertFalse(self.house.dispatch_ready(old, deadline=9))
        self.assertTrue(playback.running)
        self.assertEqual((playback.started_at, playback.ends_at), timer)
        replanned = self.house.take_intents()
        self.assertEqual(len(replanned), 1)
        intent = replanned[0]
        self.assertEqual((intent.light, intent.operation, intent.run), ("area", "replan", old.run))
        self.assertEqual(intent.generation, old.generation + 1)
        self.assertEqual(intent.layout_revision, edit.layout.revision)
        self.assertAlmostEqual(intent.phase, phase)
        self.assertAlmostEqual(playback.phase_now(self.clock()), phase)
        self.assertEqual(intent.settings, old.settings)
        self.assertEqual(self.house.status(), before)
        self.assertFalse(self.house.dispatch_ready(old, deadline=9))
        self.assertEqual(self.house.take_intents(), [])
        self.assertTrue(self.house.dispatch_ready(intent, deadline=9))
        self.assertEqual([entry.adapter.events for entry in self.registry], captures)
        self.assertEqual(self.stop().body["results"][-1]["outcome"], "accepted")
        self.assertFalse(playback.running)

    def test_engine_repaints_keep_ownership_phase_timer_and_current_target(self):
        for repaint in ("layout", "recipe", "mapping", "brightness"):
            with self.subTest(repaint=repaint):
                self.setUp()
                self.start()
                old = next(i for i in self.house.take_intents() if i.light == "strip")
                playback = self.playbacks["strip"]
                self.clock.advance(6)
                before, phase = self.house.status(), playback.phase_now(self.clock())
                timer = playback.started_at, playback.ends_at
                if repaint == "recipe":
                    self.library.roots["rainbow"] = recipe(bri=55, tempo=60)
                    # The shared engine checkpoints phase before applying tempo.
                    playback.phase, playback.phase_at = phase, self.clock.mono
                    playback.settings.update(brightness=55, round=60)
                elif repaint == "mapping":
                    self.maps["strip"] = dict(source="colours", **recipe(bri=65, tempo=120))
                    playback.phase, playback.phase_at = phase, self.clock.mono
                    playback.settings.update(brightness=65, round=120)
                elif repaint == "brightness":
                    playback.settings["brightness"] = 25
                else:
                    adapter = self.registry.get("strip").adapter
                    layout = adapter.read_layout()
                    adapter.read_layout = lambda **kwargs: replace(layout, revision="f" * 64)
                playback.sent = {"frame": "old"}
                self.assertTrue(self.house.replan("strip", deadline=9))
                intent = self.house.take_intents()[0]
                self.assertEqual(intent.operation, "replan")
                self.assertEqual(intent.generation, old.generation + 1)
                self.assertEqual(intent.target, self.house._effective(self.library, "rainbow", "strip"))
                self.assertEqual(intent.settings, playback.settings)
                self.assertAlmostEqual(intent.phase, phase)
                self.assertEqual((playback.started_at, playback.ends_at), timer)
                self.assertIsNone(playback.sent)
                self.assertEqual(self.house.status(), before)
                self.assertFalse(self.house.dispatch_ready(old, deadline=9))
                self.house.failed(old, "device-unreachable")
                self.house.ended("strip", old.generation, "timer")
                self.assertTrue(playback.running)
                self.assertTrue(self.house.dispatch_ready(intent, deadline=9))
                self.assertEqual(self.stop().body["results"][-1]["outcome"], "accepted")
                self.assertFalse(playback.running)

    def test_replan_samples_phase_after_guard_without_extending_timer(self):
        self.start()
        self.house.take_intents()
        playback = self.playbacks["strip"]
        timer = playback.started_at, playback.ends_at
        self.clock.advance(6)
        self.snapshot_hook(lambda *args: self.clock.advance(.5))
        self.assertTrue(self.house.replan("strip", deadline=9))
        intent = self.house.take_intents()[0]
        self.assertEqual(intent.at.mono, 6.5)
        self.assertAlmostEqual(intent.phase, (.375 + 6.5 / 48) % 1)
        self.assertEqual((playback.started_at, playback.ends_at), timer)

    def test_replan_never_adopts_independent_work_or_revives_ended_members(self):
        self.start()
        self.house.take_intents()
        for light in ("strip", "listed"):
            self.house.detach(light)
            before = deepcopy(self.playbacks[light])
            self.assertFalse(self.house.replan(light, deadline=3))
            self.assertEqual(self.playbacks[light], before)
        self.house.ended("panels", self.playbacks["panels"].generation, "timer")
        before = deepcopy(self.playbacks["panels"])
        self.assertFalse(self.house.replan("panels", deadline=3))
        self.assertEqual(self.playbacks["panels"], before)
        self.assertEqual(self.house.take_intents(), [])

    def test_ready_layout_changed_inside_guard_is_replanned_at_dispatch(self):
        layouts = self.hue_house()
        self.start()
        old = self.house.take_intents()[0]
        changed = replace(layouts["area"], revision="f" * 64)
        self.snapshot_hook(lambda *args: layouts.update(area=changed))
        self.assertFalse(self.house.dispatch_ready(old, deadline=3))
        self.assertTrue(self.playbacks["area"].running)
        intent = self.house.take_intents()[0]
        self.assertEqual(intent.layout_revision, changed.revision)
        self.assertTrue(self.house.dispatch_ready(intent, deadline=3))

    def test_replan_retries_ready_layout_change_during_guard_without_losing_member(self):
        layouts = self.hue_house()
        self.start()
        old = self.house.take_intents()[0]
        changed = replace(layouts["area"], revision="f" * 64)
        self.snapshot_hook(lambda *args: layouts.update(area=changed))
        self.assertTrue(self.house.replan("area", deadline=3))
        intent = self.house.take_intents()[0]
        self.assertEqual(intent.layout_revision, changed.revision)
        self.assertEqual(intent.generation, old.generation + 1)
        self.assertTrue(self.playbacks["area"].running)

    def test_replan_guard_supersession_never_cancels_independent_generation(self):
        layouts = self.hue_house()
        self.start()
        self.house.take_intents()
        playback = self.playbacks["area"]
        def guard(*args):
            self.house.detach("area")
            playback.generation += 1
            layouts["area"] = replace(layouts["area"], revision="f" * 64)
            self.library.participation["area"] = False
        self.snapshot_hook(guard)
        self.assertFalse(self.house.replan("area", deadline=3))
        self.assertTrue(playback.running)
        self.assertEqual(playback.generation, 2)
        self.assertEqual(self.house.take_intents(), [])

    def test_replan_rechecks_guard_and_membership_and_drops_unsafe_output(self):
        for change in ("syncing", "target-removed", "opt-out", "detach-in-guard"):
            with self.subTest(change=change):
                self.setUp()
                self.start()
                self.house.take_intents()
                if change == "syncing":
                    self.registry.get("strip").adapter.fault(external_sync=True)
                elif change == "target-removed":
                    self.maps.pop("strip")
                elif change == "opt-out":
                    self.library.participation["strip"] = False
                else:
                    self.snapshot_hook(lambda *args: self.house.detach("strip"))
                self.assertFalse(self.house.replan("strip", deadline=3))
                intents = self.house.take_intents()
                self.assertEqual([i.operation for i in intents], ["look"] if change == "opt-out" else [])
                self.assertTrue(self.playbacks["pendant"].running)
                self.assertEqual(self.playbacks["strip"].running, change == "detach-in-guard")

    def test_house_rejects_the_old_io_guard_interface(self):
        # An authoritative reader cannot accidentally retain its old locked
        # callback role; integration must explicitly supply the snapshot API.
        with self.assertRaises(TypeError):
            House(self.registry, self.playbacks, lambda: self.library, clock=self.clock,
                  guard=lambda *args: self.fail("transport read under controller lock"))

    def test_locked_paths_only_consume_background_guard_observations(self):
        for operation in ("start", "stop", "dispatch", "replan", "stage", "prepare"):
            with self.subTest(operation=operation):
                self.setUp()
                self.hue_house()
                reads = []
                def background_read():
                    self.assertFalse(self.house.lock._is_owned())
                    reads.append(self.clock().mono)
                    self.guards["area"] = GuardObservation(self.clock(), "direct")
                background_read()
                self.start()
                old = self.house.take_intents()[0]
                edit = self.stage("area")
                snapshots = []
                def read_guard(light, *, at):
                    snapshots.append(self.house.lock._is_owned())
                    return self.guards.get(light)
                self.house.read_guard = read_guard
                adapter = self.registry.get("area").adapter
                with patch.object(adapter, "refresh", side_effect=AssertionError("request-triggered refresh")):
                    if operation == "start":
                        self.assertEqual(self.start().status, 200)
                    elif operation == "stop":
                        self.assertEqual(self.stop().status, 200)
                    elif operation == "dispatch":
                        self.assertIs(self.house.dispatch_ready(old), DispatchDecision.READY)
                    elif operation == "replan":
                        self.assertTrue(self.house.replan("area"))
                    elif operation == "stage":
                        self.stage("area")
                    else:
                        with self.house.lock:
                            prepared = self.house.prepare_participation(edit, deadline=3)
                            self.assertIsNone(prepared.failure)
                self.assertIn(True, snapshots)
                self.assertEqual(reads, [0])  # no synchronous guard I/O at any gate

    def test_guard_snapshot_freshness_order_and_route_are_enforced(self):
        self.hue_house()
        self.clock.advance(2)
        self.assertEqual(self.start().status, 200)  # inclusive 2s boundary
        old = self.house.take_intents()[0]
        self.clock.advance(.0001)
        self.assertIs(self.house.dispatch_ready(old), DispatchDecision.SKIPPED)
        self.assertEqual(self.house.status()["members"][0],
                         dict(light="area", state="failed", reason="sync-unknown"))
        self.assertFalse(self.playbacks["area"].running)
        for observed in (None, GuardObservation(self.clock(), "direct", ordered=False),
                         GuardObservation(None, "direct"),
                         GuardObservation(self.clock(), "home-assistant"),
                         GuardObservation(replace(self.clock(), mono=self.clock.mono + 1), "direct"),
                         GuardObservation(self.clock(), "direct", reason="syncing")):
            with self.subTest(observed=observed):
                self.guards["area"] = observed
                reply = self.start()
                self.assertEqual(reply.status, 409)
                self.assertEqual(reply.body["results"][-1]["reason"],
                                 "syncing" if observed is not None and observed.reason == "syncing" else "sync-unknown")
                self.assertEqual(self.house.take_intents(), [])

    def test_mixed_registry_only_hue_requires_guard_snapshots(self):
        from test_layout_overlay import device_layout
        self.registry = LightRegistry(
            (config("pendant", 1, adapter="pendant"), config("area", 2, adapter="hue"),
             config("strip", 3), config("panels", 4, adapter="nanoleaf"),
             config("sky", 5, adapter="lametric-sky", mode="home-assistant")),
            lambda cfg: MemoryAdapter(cfg, clock=self.clock))
        self.refresh()
        self.playbacks = {entry.config.adapter.light: Playback(settings(entry.config.adapter.light))
                          for entry in self.registry}
        self.library = replace(self.library,
                               targets={"rainbow": {light: {"source": "self"} for light in self.playbacks}},
                               participation={light: True for light in self.playbacks})
        layout = device_layout()
        self.guards = {}  # Only the Hue area has a background guard owner.
        reads = []
        def read_guard(light, *, at):
            reads.append(light)
            return self.guards.get(light)
        self.house = House(self.registry, self.playbacks, lambda: self.library, clock=self.clock,
                           read_guard=read_guard,
                           read_layout=lambda light, **kwargs: layout if light == "area" else
                           self.registry.get(light).adapter.read_layout(**kwargs))
        events = [deepcopy(entry.adapter.events) for entry in self.registry]
        unguarded = set(self.playbacks) - {"area"}
        for observed in (None, GuardObservation(self.clock(), "direct")):
            self.guards["area"] = observed
            reply = self.start()
            results = {result["light"]: result for result in reply.body["results"]}
            self.assertEqual(reply.status, 200)
            for light in unguarded:
                self.assertEqual(results[light], dict(light=light, outcome="accepted", reason=None))
            self.assertEqual(results["area"], dict(light="area", outcome="refused", reason="sync-unknown")
                             if observed is None else dict(light="area", outcome="accepted", reason=None))
            intents = {intent.light: intent for intent in self.house.take_intents()}
        self.assertTrue(reads)
        self.assertEqual(set(reads), {"area"})
        # Health/layout are still fresh; only the Hue guard crosses its 2s limit.
        self.clock.advance(2.0001)
        for light in unguarded:
            before = deepcopy(self.playbacks[light])
            self.assertIs(self.house.dispatch_ready(intents[light]), DispatchDecision.READY)
            self.assertTrue(self.house.replan(light))
            intent = self.house.take_intents()[0]
            self.assertIs(self.house.dispatch_ready(intent), DispatchDecision.READY)
            self.assertEqual((self.playbacks[light].started_at, self.playbacks[light].ends_at),
                             (before.started_at, before.ends_at))
            edit = self.stage(light)
            prepared = self.house.prepare_participation(edit, deadline=self.clock.mono + 3)
            self.assertIsNone(prepared.failure)
            self.assertFalse(prepared.repair_required)
        self.assertIs(self.house.dispatch_ready(intents["area"]), DispatchDecision.SKIPPED)
        self.assertFalse(self.house.replan("area"))
        members = {member["light"]: member for member in self.house.status()["members"]}
        self.assertEqual(members["area"], dict(light="area", state="failed", reason="sync-unknown"))
        for light in unguarded:
            self.assertEqual(members[light], dict(light=light, state="running", reason=None))
        # The same stale Hue-only reader cannot refuse unrelated Stop or Start.
        for result in self.stop().body["results"]:
            if result["light"] in unguarded:
                self.assertEqual(result["outcome"], "accepted")
        for result in self.start().body["results"]:
            self.assertEqual(result["outcome"], "refused" if result["light"] == "area" else "accepted")
            self.assertEqual(result["reason"], "sync-unknown" if result["light"] == "area" else None)
        self.assertEqual([entry.adapter.events for entry in self.registry], events)
        self.assertEqual(set(reads), {"area"})

    def test_hue_ha_route_still_requires_a_fresh_reviewed_guard(self):
        self.hue_house(mode="home-assistant")
        self.assertEqual(self.registry.get("area").adapter.truth().state, "ready")
        self.guards["area"] = None
        self.assertEqual(self.start().body["results"][-1]["reason"], "sync-unknown")
        self.guards["area"] = GuardObservation(self.clock(), "home-assistant")
        self.assertEqual(self.start().body["results"][-1]["outcome"], "accepted")
        intent = self.house.take_intents()[0]
        self.clock.advance(2.0001)
        self.assertIs(self.house.dispatch_ready(intent), DispatchDecision.SKIPPED)
        self.assertEqual(self.house.status()["members"],
                         [dict(light="area", state="failed", reason="sync-unknown")])

    def test_malformed_required_guard_snapshot_is_sync_unknown(self):
        # P06: malformed snapshots must remain per-light refusals, never 500.
        self.hue_house()
        self.library.participation["pendant"] = True
        for observed in ({}, {"ordered": True, "at": self.clock(), "route": "direct"},
                         "invalid", object(),
                         GuardObservation(replace(self.clock(), mono="invalid"), "direct"),
                         GuardObservation(self.clock(), "direct", reason={}),
                         GuardObservation(self.clock(), "direct", reason=[])):
            with self.subTest(observed=observed):
                self.guards["area"] = observed
                reply = self.start()
                self.assertEqual(reply.status, 200)
                self.assertEqual(reply.body["results"][0], dict(light="pendant", outcome="accepted", reason=None))
                self.assertEqual(reply.body["results"][-1], dict(light="area", outcome="refused", reason="sync-unknown"))
                self.assertEqual([intent.light for intent in self.house.take_intents()], ["pendant"])

    def test_stale_guard_refuses_each_locked_gate_without_refresh(self):
        for operation in ("start", "stop", "replan", "stage", "prepare"):
            with self.subTest(operation=operation):
                self.setUp()
                self.hue_house()
                self.start()
                self.house.take_intents()
                edit = self.stage("area")
                self.clock.advance(2.0001)
                if operation == "start":
                    self.assertEqual(self.start().body["results"][-1]["reason"], "sync-unknown")
                elif operation == "stop":
                    self.assertEqual(self.stop().body["results"][-1]["reason"], "sync-unknown")
                elif operation == "replan":
                    self.assertFalse(self.house.replan("area"))
                    self.assertEqual(self.house.status()["members"][0]["reason"], "sync-unknown")
                elif operation == "stage":
                    self.refused("sync-unknown", lambda: self.stage("area"))
                    self.assertTrue(self.library.participation["area"])
                else:
                    prepared = self.house.prepare_participation(edit, deadline=5)
                    self.assertEqual(prepared.failure, "sync-unknown")
                    self.assertFalse(prepared.repair_required)
                self.assertEqual(self.house.take_intents(), [])

    def test_replan_rechecks_mapping_root_and_visibility_after_snapshot(self):
        # O10: each change races the captured library without a generation bump.
        for change in ("mapping", "root", "visibility"):
            with self.subTest(change=change):
                self.setUp()
                self.start()
                self.house.take_intents()
                calls = []
                def update_once(*args):
                    calls.append(args[0])
                    if len(calls) == 1:
                        if change == "mapping":
                            self.maps["strip"] = dict(source="colours", **recipe(bri=37))
                        elif change == "root":
                            self.library.roots["rainbow"] = recipe(bri=42)
                        else:
                            self.library = replace(self.library, visible=frozenset(("other",)))
                self.snapshot_hook(update_once)
                queued = self.house.replan("strip")
                intents = self.house.take_intents()
                if change == "visibility":
                    self.assertFalse(queued)
                    self.assertFalse(self.playbacks["strip"].running)
                    self.assertEqual(intents, [])
                else:
                    self.assertTrue(queued)
                    self.assertEqual(len(intents), 1)
                    self.assertEqual(intents[0].target["bri"], 37 if change == "mapping" else 42)
                    self.assertGreaterEqual(len(calls), 3)  # retried the changed snapshot

    def test_replan_hidden_program_detaches_without_a_look(self):
        # O15: a retained root is not permission to replan a hidden program.
        self.start()
        old = next(i for i in self.house.take_intents() if i.light == "strip")
        self.library = replace(self.library, visible=frozenset(("other",)))
        self.assertIn("rainbow", self.library.roots)
        self.assertFalse(self.house.replan("strip"))
        self.assertEqual(self.house.status()["members"][-1], dict(light="strip", state="detached", reason="user"))
        self.assertEqual(self.playbacks["strip"].last_end["look"], "none")
        self.assertEqual(self.house.take_intents(), [])
        self.assertFalse(self.house.dispatch_ready(old))
        self.assertTrue(self.playbacks["pendant"].running)

    def test_replan_unknown_runtime_error_fails_only_the_member_as_cache_stale(self):
        # O18: unexpected internal data never becomes unsupported or raw text.
        self.start()
        old = next(i for i in self.house.take_intents() if i.light == "strip")
        with patch.object(self.registry.get("strip").adapter, "read_layout",
                          side_effect=RuntimeError("synthetic private projection detail")):
            self.assertFalse(self.house.replan("strip"))
        self.assertEqual(self.house.status()["members"][-1], dict(light="strip", state="failed", reason="cache-stale"))
        self.assertFalse(self.playbacks["strip"].running)
        self.assertTrue(self.playbacks["pendant"].running)
        self.assertEqual(self.house.take_intents(), [])
        self.assertFalse(self.house.dispatch_ready(old))

    def test_replan_committed_opt_out_uses_captured_then_look_without_layout(self):
        for look in ("default", "off"):
            with self.subTest(look=look):
                self.setUp()
                self.start()
                old = next(i for i in self.house.take_intents() if i.light == "strip")
                playback = self.playbacks["strip"]
                playback.settings["end"], playback.chosen_colour = look, {"ct": 333}
                self.library.participation["strip"] = False
                def change_capture(*args):
                    playback.settings["end"], playback.chosen_colour = "off", {"ct": 444}
                self.snapshot_hook(change_capture)
                with patch.object(self.house, "read_layout",
                                  side_effect=AssertionError("opt-out depends on layout")):
                    self.assertFalse(self.house.replan("strip"))
                    intents = self.house.take_intents()
                    self.assertEqual(len(intents), 1)
                    intent = intents[0]
                    self.assertEqual((intent.operation, intent.look), ("look", look))
                    self.assertEqual(intent.colour, {"ct": 333} if look == "default" else None)
                    self.assertEqual((intent.power_brightness, intent.power_transition), (200, 2))
                    self.assertIs(self.house.dispatch_ready(intent), DispatchDecision.READY)
                self.assertEqual(self.house.status()["members"][-1], dict(light="strip", state="detached", reason="opt-out"))
                self.assertEqual(playback.last_end["look"], look)
                self.assertFalse(self.house.dispatch_ready(old))
                self.assertTrue(self.playbacks["pendant"].running)

    def test_replan_opt_out_never_schedules_an_unsafe_look(self):
        for path in ("replan", "publish"):
            with self.subTest(path=path):
                self.setUp()
                self.start()
                old = next(intent for intent in self.house.take_intents() if intent.light == "strip")
                edit = self.stage()
                self.registry.get("strip").adapter.fault(external_sync=True)
                if path == "replan":
                    self.library.participation["strip"] = False
                    self.assertFalse(self.house.replan("strip"))
                else:
                    result = self.commit(edit)
                    self.assertTrue(result.committed)
                    self.assertFalse(result.repair_required)
                self.assertEqual(self.house.status()["members"][-1], dict(light="strip", state="detached", reason="opt-out"))
                self.assertEqual(self.playbacks["strip"].last_end["look"], "none")
                self.assertEqual(self.house.take_intents(), [])
                self.assertFalse(self.playbacks["strip"].running)
                self.assertIs(self.house.dispatch_ready(old), DispatchDecision.SKIPPED)
                self.assertTrue(self.playbacks["pendant"].running)

    def test_replan_opt_out_rechecks_library_after_look_preflight(self):
        # P15: a newer committed opt-in supersedes the captured opt-out look.
        self.hue_house()
        self.start()
        old = self.house.take_intents()[0]
        before = deepcopy(self.playbacks["area"])
        self.library = replace(self.library, revision=8, participation=dict(pendant=False, area=False))
        reads = []
        def read_guard(light, *, at):
            reads.append(light)
            if len(reads) == 1:
                self.library = replace(self.library, revision=9, participation=dict(pendant=False, area=True))
            return self.guards[light]
        self.house.read_guard = read_guard
        self.assertTrue(self.house.replan("area"))
        intents = self.house.take_intents()
        self.assertEqual(len(intents), 1)
        self.assertEqual(intents[0].operation, "replan")
        self.assertEqual(intents[0].generation, old.generation + 1)
        self.assertEqual(self.playbacks["area"].last_end, before.last_end)
        self.assertEqual((self.playbacks["area"].started_at, self.playbacks["area"].ends_at),
                         (before.started_at, before.ends_at))
        self.assertEqual(self.house.status()["members"], [dict(light="area", state="running", reason=None)])
        self.assertIs(self.house.dispatch_ready(intents[0]), DispatchDecision.READY)

    def test_opt_out_budget_expires_inside_look_preflight_and_retries_then_look(self):
        # Q08: expiry inside the reader must defer, preserving ownership.
        self.hue_house()
        self.start()
        self.house.take_intents()
        before = deepcopy(self.playbacks["area"])
        self.library.participation["area"] = False
        def expired_reader(light, *, at):
            observation = self.guards[light]
            self.clock.advance(2)
            return observation
        self.house.read_guard = expired_reader
        self.assertFalse(self.house.replan("area", deadline=self.clock.mono + 2))
        self.assertEqual(self.playbacks["area"], before)
        self.assertTrue(self.house._owned("area"))
        self.assertEqual(self.house.take_intents(), [])
        self.playbacks["area"].settings["end"] = "off"
        self.guards["area"] = GuardObservation(self.clock(), "direct")
        self.house.read_guard = lambda light, **kwargs: self.guards[light]
        self.assertFalse(self.house.replan("area"))
        intent, = self.house.take_intents()
        self.assertEqual((intent.operation, intent.look), ("look", "off"))
        self.assertEqual(intent.generation, before.generation + 1)
        self.assertEqual(self.house.status()["members"], [dict(light="area", state="detached", reason="opt-out")])

    def test_dispatch_triggered_replan_defers_while_member_stays_owned(self):
        # P17: dispatch preflight succeeds, then the shared budget expires in replan.
        layouts = self.hue_house()
        self.start()
        old = self.house.take_intents()[0]
        before = deepcopy(self.playbacks["area"])
        layouts["area"] = replace(layouts["area"], revision="f" * 64)
        read_library = self.house.read_library
        def exhaust_budget():
            self.clock.advance(2)
            return read_library()
        with patch.object(self.house, "read_library", side_effect=exhaust_budget):
            self.assertIs(self.house.dispatch_ready(old), DispatchDecision.DEFERRED)
        self.assertEqual(self.playbacks["area"], before)
        self.assertTrue(self.house._owned("area"))
        self.assertEqual(self.house.take_intents(), [])
        # A fresh background budget can queue the repaint without new user intent.
        self.assertIs(self.house.dispatch_ready(old), DispatchDecision.REPLAN_QUEUED)
        intent = self.house.take_intents()[0]
        self.assertEqual(intent.operation, "replan")
        self.assertIs(self.house.dispatch_ready(intent), DispatchDecision.READY)

    def test_dispatch_distinguishes_queued_replan_from_independent_repaint(self):
        for detached in (False, True):
            with self.subTest(detached=detached):
                self.setUp()
                layouts = self.hue_house()
                self.start()
                old = self.house.take_intents()[0]
                if detached:
                    self.house.detach("area")
                before = deepcopy(self.playbacks["area"])
                layouts["area"] = replace(layouts["area"], revision="f" * 64)
                decision = self.house.dispatch_ready(old)
                self.assertFalse(decision)
                self.assertIs(decision, DispatchDecision.NOT_MEMBER if detached else DispatchDecision.REPLAN_QUEUED)
                intents = self.house.take_intents()
                self.assertEqual(len(intents), 0 if detached else 1)
                if detached:
                    self.assertEqual(self.playbacks["area"], before)
                else:
                    self.assertIs(self.house.dispatch_ready(intents[0]), DispatchDecision.READY)

    def test_background_budget_is_new_bounded_and_shared_by_retries(self):
        self.start()
        self.house.take_intents()
        self.clock.advance(60)
        self.refresh()
        before = deepcopy(self.playbacks["strip"])
        self.assertFalse(self.house.replan("strip", deadline=3))
        self.assertEqual(self.playbacks["strip"], before)
        with patch.object(self.house, "_preflight", wraps=self.house._preflight) as preflight:
            self.assertTrue(self.house.replan("strip"))
        self.assertEqual({call.args[4] for call in preflight.call_args_list}, {62})
        self.house.take_intents()
        before = deepcopy(self.playbacks["strip"])
        def churn(*args):
            self.library = replace(self.library, revision=self.library.revision + 1)
            self.clock.advance(.4)
        self.snapshot_hook(churn)
        with patch.object(self.house, "_preflight", wraps=self.house._preflight) as preflight:
            self.assertFalse(self.house.replan("strip", deadline=99))
        self.assertEqual({call.args[4] for call in preflight.call_args_list}, {62})
        self.assertEqual(self.playbacks["strip"], before)
        self.assertEqual(self.house.take_intents(), [])

    def test_background_budget_includes_controller_lock_waits(self):
        for operation in ("replan", "dispatch"):
            with self.subTest(operation=operation):
                self.setUp()
                self.start()
                old = next(i for i in self.house.take_intents() if i.light == "strip")
                before = deepcopy(self.playbacks["strip"])
                captured, finished = Event(), Event()
                result, failures = [], []
                original_budget = self.house._background_deadline
                def budget(deadline):
                    value = original_budget(deadline)
                    captured.set()
                    return value
                def worker():
                    try:
                        result.append(self.house.replan("strip") if operation == "replan" else
                                      self.house.dispatch_ready(old))
                    except Exception as error:
                        failures.append(error)
                    finally:
                        finished.set()
                with patch.object(self.house, "_background_deadline", side_effect=budget):
                    with self.house.lock:
                        thread = Thread(target=worker)
                        thread.start()
                        self.assertTrue(captured.wait(5))
                        self.assertFalse(finished.is_set())
                        self.clock.advance(3)
                    thread.join(5)
                self.assertFalse(thread.is_alive())
                self.assertEqual(failures, [])
                self.assertEqual(result, [False] if operation == "replan" else [DispatchDecision.DEFERRED])
                self.assertEqual(self.playbacks["strip"], before)
                self.assertEqual(self.house.take_intents(), [])

    def test_background_budget_projection_error_still_fences_member(self):
        for operation in ("replan", "dispatch"):
            with self.subTest(operation=operation):
                self.setUp()
                self.start()
                old = next(i for i in self.house.take_intents() if i.light == "strip")
                with patch.object(self.house, "_background_deadline", side_effect=RuntimeError("synthetic budget failure")):
                    result = self.house.replan("strip") if operation == "replan" else self.house.dispatch_ready(old)
                self.assertFalse(result)
                self.assertFalse(self.playbacks["strip"].running)
                self.assertEqual(self.house.status()["members"][-1], dict(light="strip", state="failed", reason="cache-stale"))
                self.assertTrue(self.playbacks["pendant"].running)
                self.assertFalse(self.house.dispatch_ready(old))

    def test_start_rechecks_guard_age_at_final_acceptance(self):
        self.hue_house()
        calls = []
        def cross_freshness_boundary(*args):
            calls.append(args[0])
            if len(calls) == 2:  # acceptance snapshot captured before final pass
                self.clock.advance(2.0001)
        self.snapshot_hook(cross_freshness_boundary)
        reply = self.start()
        self.assertEqual(reply.status, 409)
        self.assertEqual(reply.body["results"][-1]["reason"], "sync-unknown")
        self.assertIsNone(self.house.run)
        self.assertEqual(self.house.take_intents(), [])

    def test_ambiguity_is_reported_before_engine_generation_invalidation(self):
        self.start()
        old = next(i for i in self.house.take_intents() if i.light == "strip")
        with self.house.lock:
            self.house.failed(old, "ambiguous-command")
            self.playbacks["strip"].generation += 1  # engine quarantine fence
        self.assertEqual(self.house.status()["members"][-1],
                         dict(light="strip", state="failed", reason="ambiguous-command"))
        self.assertFalse(self.house.dispatch_ready(old))
        self.assertTrue(self.playbacks["pendant"].running)

    def slow_write(self, edit, during_io):
        """Block writer I/O by observable barriers, never timing assumptions."""
        writing, durable = Event(), Event()
        result, failures = [], []
        def writer():
            try:
                writing.set()
                if not durable.wait(5):
                    raise AssertionError("writer barrier stalled")
                result.append(self.commit(edit))
            except BaseException as error:
                failures.append(error)
        thread = Thread(target=writer)
        thread.start()
        try:
            self.assertTrue(writing.wait(5), "writer never reached I/O")
            during_io()
        finally:
            durable.set()
            thread.join(5)
        self.assertFalse(thread.is_alive(), "writer did not finish")
        self.assertEqual(failures, [])
        self.assertEqual(len(result), 1)
        self.assertTrue(result[0].committed)
        return result[0]

    def test_slow_uncheck_across_start_ends_current_member_with_own_then(self):
        edit = self.stage()
        self.playbacks["strip"].settings["end"] = "off"
        self.slow_write(edit, self.start)
        self.assertFalse(self.playbacks["strip"].running)
        self.assertFalse(self.library.participation["strip"])
        looks = [i for i in self.house.take_intents() if i.light == "strip" and i.operation == "look"]
        self.assertEqual([i.look for i in looks], ["off"])
        self.assertEqual(self.house.status()["members"][-1]["reason"], "opt-out")
        self.stop()
        self.assertFalse(self.house.status()["running"])

    def test_slow_enable_across_start_joins_current_run(self):
        self.library.participation["strip"] = False
        edit = self.stage(enabled=True)
        self.slow_write(edit, self.start)
        self.assertTrue(self.playbacks["strip"].running)
        self.assertEqual([m["light"] for m in self.house.status()["members"]], ["pendant", "panels", "strip"])
        self.assertEqual([i.light for i in self.house.take_intents()], ["pendant", "panels", "strip"])

    def test_slow_checkbox_across_stop_never_rejoins_or_looks_twice(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                self.setUp()
                self.library.participation["strip"] = not enabled
                self.start()
                self.house.take_intents()
                edit = self.stage(enabled=enabled)
                self.slow_write(edit, self.stop)
                intents = self.house.take_intents()
                self.assertTrue(all(i.operation == "look" for i in intents))
                self.assertEqual(sum(i.light == "strip" for i in intents), 0 if enabled else 1)
                self.assertFalse(self.house.status()["running"])

    def test_stop_reconciles_every_owned_member_with_committed_opt_out(self):
        self.start()
        self.house.take_intents()
        self.playbacks["strip"].settings["end"] = "off"
        self.library = replace(self.library, revision=8, participation=dict(self.library.participation, strip=False))
        reply = self.stop(look="default")
        self.assertEqual(reply.body["results"][-1]["outcome"], "accepted")
        self.assertFalse(reply.body["status"]["running"])
        self.assertEqual(reply.body["status"]["members"][-1], dict(light="strip", state="detached", reason="opt-out"))
        look = next(i for i in self.house.take_intents() if i.light == "strip")
        self.assertEqual(look.look, "off")

    def test_slow_uncheck_recaptures_changed_runs_then_look_and_colour_before_publish(self):
        for end in ("default", "off"):
            with self.subTest(end=end):
                self.setUp()
                playback = self.playbacks["strip"]
                playback.settings["end"] = "off" if end == "default" else "default"
                playback.chosen_colour = {"ct": 370}
                self.start()
                edit = self.stage()
                staged = deepcopy(edit)
                def new_run():
                    playback.settings["end"] = end
                    playback.chosen_colour = {"hue": 180, "sat": 75}
                    self.start(program="other")
                    self.house.take_intents()
                    def guard(*args):
                        playback.settings["end"] = "off" if end == "default" else "default"
                        playback.chosen_colour = {"ct": 444}
                    self.snapshot_hook(guard)
                result = self.slow_write(edit, new_run)
                self.assertFalse(result.repair_required)
                self.assertEqual(edit, staged)
                look = self.house.take_intents()[0]
                self.assertEqual(look.look, end)
                self.assertEqual(look.colour, {"hue": 180, "sat": 75} if end == "default" else None)
                self.assertEqual(playback.last_end["look"], end)

    def test_prepared_then_look_and_colour_are_captured_before_guard_and_publication(self):
        self.start()
        self.house.take_intents()
        playback = self.playbacks["strip"]
        playback.chosen_colour = {"ct": 333}
        edit = self.stage()
        # Same generation: preserve the initially accepted checkbox capture.
        playback.settings["end"] = "off"
        playback.chosen_colour["ct"] = 444
        def guard(*args):
            playback.chosen_colour["ct"] = 455
        self.snapshot_hook(guard)
        prepared = self.house.prepare_participation(edit, deadline=3)
        self.assertEqual((prepared.look, prepared.colour), ("default", {"ct": 333}))
        playback.chosen_colour = {"hue": 180, "sat": 75}
        self.library = replace(self.library, revision=8, participation=dict(self.library.participation, strip=False))
        result = self.house.publish_participation(prepared, library=self.library)
        self.assertFalse(result.repair_required)
        intent = self.house.take_intents()[0]
        self.assertEqual((intent.look, intent.colour), ("default", {"ct": 333}))
        self.assertEqual(playback.last_end["look"], "default")

    def test_publish_mismatch_cancels_still_owned_committed_opt_out_without_look(self):
        self.start()
        old = next(i for i in self.house.take_intents() if i.light == "strip")
        edit = self.stage()
        prepared = self.house.prepare_participation(edit, deadline=3)
        self.start(program="other")
        self.house.take_intents()
        current_generation = self.playbacks["strip"].generation
        self.library = replace(self.library, revision=8, participation=dict(self.library.participation, strip=False))
        result = self.house.publish_participation(prepared, library=self.library)
        self.assertTrue(result.committed)
        self.assertTrue(result.repair_required)
        self.assertFalse(self.playbacks["strip"].running)
        self.assertEqual(self.playbacks["strip"].generation, current_generation + 1)
        self.assertEqual(self.house.status()["members"][-1], dict(light="strip", state="detached", reason="opt-out"))
        self.assertEqual(self.house.take_intents(), [])
        self.assertFalse(self.house.dispatch_ready(old, deadline=3))
        self.assertTrue(self.playbacks["pendant"].running)

    def test_prepare_passive_recheck_blocks_guard_invalidated_layout(self):
        self.library.participation["strip"] = False
        self.start()
        self.house.take_intents()
        edit = self.stage(enabled=True)
        adapter = self.registry.get("strip").adapter
        layout = adapter.read_layout()
        self.snapshot_hook(lambda *args: setattr(adapter, "read_layout", lambda **kwargs: replace(layout, revision="f" * 64)))
        result = self.commit(edit)
        self.assertTrue(result.committed)
        self.assertFalse(result.repair_required)
        self.assertTrue(self.library.participation["strip"])
        self.assertFalse(self.playbacks["strip"].running)
        self.assertEqual(self.house.status()["members"][-1], dict(light="strip", state="failed", reason="cache-stale"))
        self.assertEqual(self.house.take_intents(), [])

    def test_prepare_clock_and_invalid_reference_failures_are_committed_repair(self):
        for fault in ("clock", "reference"):
            with self.subTest(fault=fault):
                self.setUp()
                self.start()
                self.house.take_intents()
                edit = self.stage()
                if fault == "reference":
                    edit = replace(edit, light="unknown")
                    prepared = self.house.prepare_participation(edit, deadline=3)
                else:
                    with patch.object(self.house, "clock", side_effect=RuntimeError("synthetic clock failure")):
                        prepared = self.house.prepare_participation(edit, deadline=3)
                self.assertTrue(prepared.repair_required)
                self.assertEqual(prepared.failure, "cache-stale")
                self.library = replace(self.library, revision=8, participation=dict(self.library.participation, strip=False))
                result = self.house.publish_participation(prepared, library=self.library)
                self.assertTrue(result.committed)
                self.assertTrue(result.repair_required)
                self.assertEqual(self.house.take_intents(), [])
                if fault == "clock":
                    self.assertFalse(self.playbacks["strip"].running)

    def test_postcommit_publisher_is_pure_and_inconsistency_returns_committed_repair(self):
        self.start()
        edit = self.stage()
        prepared = self.house.prepare_participation(edit, deadline=3)
        self.library = replace(self.library, revision=8, participation=dict(self.library.participation, strip=False))
        with patch.object(self.house, "clock", side_effect=AssertionError("clock after commit")), \
             patch.object(self.house, "read_library", side_effect=AssertionError("read after commit")), \
             patch.object(self.house, "_preflight", side_effect=AssertionError("guard after commit")):
            result = self.house.publish_participation(prepared, library=self.library)
        self.assertTrue(result.committed)
        self.assertFalse(result.repair_required)
        # Host used a stale final preparation: saved write still reports committed.
        result = self.house.publish_participation(prepared, library=self.library)
        self.assertTrue(result.committed)
        self.assertTrue(result.repair_required)
        self.assertFalse(self.playbacks["strip"].running)
        for invalid in (None, replace(prepared, edit=replace(edit, light="unknown"))):
            result = self.house.publish_participation(invalid, library=self.library)
            self.assertTrue(result.committed)
            self.assertTrue(result.repair_required)

    def test_saved_join_refusal_and_callback_error_never_become_failed_write(self):
        for word in ("device-unreachable", "internal", "deadline-exceeded"):
            with self.subTest(word=word):
                self.setUp()
                self.library.participation["strip"] = False
                self.start()
                self.house.take_intents()
                edit = self.stage(enabled=True)
                def guard(*args):
                    raise AdapterError(word)
                self.snapshot_hook(guard)
                result = self.commit(edit)
                self.assertTrue(result.committed)
                self.assertEqual(result.repair_required, word != "device-unreachable")
                self.assertTrue(self.library.participation["strip"])
                self.assertEqual(self.house.status()["members"][-1]["state"], "failed")
                self.assertEqual(self.house.take_intents(), [])

    def test_postcommit_partial_apply_inconsistency_is_committed_repair_and_fences_work(self):
        self.library.participation["strip"] = False
        self.start()
        self.house.take_intents()
        edit = self.stage(enabled=True)
        prepared = self.house.prepare_participation(edit, deadline=3)
        self.library = replace(self.library, revision=8, participation=dict(self.library.participation, strip=True))
        start_member = self.house._start_member
        def faulty_apply(*args):
            start_member(*args)
            raise RuntimeError("synthetic local apply inconsistency")
        with patch.object(self.house, "_start_member", side_effect=faulty_apply):
            result = self.house.publish_participation(prepared, library=self.library)
        self.assertTrue(result.committed)
        self.assertTrue(result.repair_required)
        self.assertTrue(self.library.participation["strip"])
        self.assertFalse(self.playbacks["strip"].running)
        intent = self.house.take_intents()[0]
        self.assertFalse(self.house.dispatch_ready(intent, deadline=3))
        self.assertTrue(self.playbacks["pendant"].running)

    def test_old_end_generation_is_ignored_even_while_new_generation_is_owned(self):
        self.start()
        old = self.playbacks["strip"].generation
        self.start()
        before = deepcopy(self.playbacks["strip"])
        self.house.ended("strip", old, "timer")
        self.assertEqual(self.playbacks["strip"], before)
        self.assertEqual(self.house.status()["members"][-1]["state"], "running")

    def test_timer_end_records_members_own_look_without_enqueuing_second_look(self):
        self.playbacks["strip"].settings["end"] = "off"
        self.start()
        self.house.take_intents()
        for light in ("pendant", "strip"):
            self.house.ended(light, self.playbacks[light].generation, "timer")
        self.assertEqual(self.playbacks["pendant"].last_end, dict(at=1000, reason="timer", look="default"))
        self.assertEqual(self.playbacks["strip"].last_end, dict(at=1000, reason="timer", look="off"))
        self.assertEqual(self.house.take_intents(), [])

    def test_stale_running_member_never_projects_running_in_stopped_house(self):
        self.start(exclude=["pendant", "panels"])
        old = self.playbacks["strip"].generation
        self.playbacks["strip"].generation += 1
        self.playbacks["strip"].running = False
        self.playbacks["strip"].last_end = dict(at=1000, reason="timer", look="default")
        self.house.ended("strip", old, "timer")
        status = self.house.status()
        self.assertFalse(status["running"])
        self.assertEqual(status["members"], [dict(light="strip", state="ended", reason="timer")])

    def test_background_dispatch_expired_deadline_defers_without_cancelling_work(self):
        self.start()
        intent = self.house.take_intents()[0]
        before = deepcopy(self.playbacks[intent.light])
        self.assertIs(self.house.dispatch_ready(intent, deadline=0), DispatchDecision.DEFERRED)
        self.assertEqual(self.playbacks[intent.light], before)
        self.assertIs(self.house.dispatch_ready(intent), DispatchDecision.READY)

    def test_background_dispatch_projection_exception_fences_work(self):
        self.start()
        intent = self.house.take_intents()[0]
        with patch.object(self.registry.get(intent.light).adapter, "truth", side_effect=RuntimeError("synthetic projection failure")):
            self.assertFalse(self.house.dispatch_ready(intent, deadline=3))
        self.assertFalse(self.playbacks[intent.light].running)
        self.assertFalse(self.house.dispatch_ready(intent, deadline=3))


class BoundsTests(ErrorCase):
    def test_conservative_complete_status_type_maximum_for_controller_reservation(self):
        # This is an upper envelope, not a purported valid producer response:
        # independently maximize fields even when their maxima cannot coexist.
        # Four-byte Unicode beats any allowed name's JSON escape expansion;
        # EffectRef uses the contract's deliberately broader escaped byte bound.
        text = "\U0010ffff"
        wall = 253402300799.9999
        sha = "f" * 64
        favourite = dict(id="6", name=text * 32, colour=dict(hue=719.9999, sat=99.9999))
        last_end = dict(at=wall, reason="shutdown", look="default")
        defaults = dict(settings("l" * 24), program="s" * 24, round=3600, brightness=100,
                        offset=359, duration=1440, transition=100, plays="pingpong", direction="reverse")
        sent = dict(frame=sha, at=wall, route="home-assistant", program="s" * 24,
                    effect=dict(id="\\" * 128, name="\\" * 96), brightness=100, round=3600,
                    offset=359, transition=100, plays="pingpong", direction="reverse", confirmation="response")
        self.assertEqual(len(canonical_bytes(sent["effect"])), 467)
        playback = dict(running=False, playing="effect", started_at=wall, ends_at=wall, last_end=last_end,
                        settings=defaults, now=dict(phase=.9999, interval=3599.9999, sent=sent),
                        favourites=[favourite] * 6, chosen="6")
        summary = dict(status="unavailable", observed_at=wall, revision=sha, reason="device-unreachable")
        other = dict(id="l"*24, name=text*64, kind="hue-area", adapter="lametric-sky", mode="home-assistant",
                     devices=[dict(mac="02:00:00:00:00:00")], paired=False, reachable=False, state="needs-secret",
                     house_enabled=False, connection=dict(active="home-assistant", fallback=False,
                         reason="direct-unavailable", checked_at=wall, direct_paired=False, ha_bound=False,
                         ha_available=False, blocked="device-unreachable"),
                     capabilities=dict(on_off=False, colour=False, effects=False, spatial=False, brightness=False,
                                       pairing="power-button", transport="hue-entertainment-v2"),
                     layout=summary, effects=dict(summary, count=512), playback=playback)
        pendant_playback = deepcopy(playback)
        pendant_playback.pop("playing")
        pendant_playback["settings"]["light"] = "pendant"
        pendant_playback.update(lamps=dict(up="offline", down="unknown"), mqtt="disconnected")
        pendant_playback["now"]["sent"] = dict(up=dict(hue=359.9, sat=99.999999),
            down=dict(hue=359.9, sat=99.999999), **{key: defaults[key] for key in (
                "program", "round", "brightness", "offset", "transition", "plays", "direction")})
        pendant = dict(other, id="pendant", kind="pendant", adapter="pendant",
                       devices=[dict(z2m=text*128)] * 2, playback=pendant_playback)
        root = recipe(colours=[dict(hue=719.9999, sat=99.9999, position=round((i+1)*.1111, 4)) for i in range(8)],
                      tempo=3600, bri=100, plays="pingpong", direction="reverse")
        catalogue = dict(root, id="s"*24, names=dict(en=text*32, de=text*32), group="colour",
                         season=dict(**{"from": "9999-12-30", "to": "9999-12-31"}), edited=False)
        status = dict(contract_version=3, library_revision=MAX_REVISION, library_pending=False, server_time=wall,
                      programs=[catalogue]*63, hidden_programs=[], lights=[pendant]+[other]*15, **pendant_playback)
        # Catalogue union counts once. The largest separator count has the whole
        # union in one array; create adds its bounded own-ID wrapper separately.
        status_bytes = len(canonical_bytes(status))
        create_bytes = len(canonical_bytes(dict(id="mine-"+"f"*16, status=status)))
        self.assertLess(create_bytes, 131072)
        self.assertGreater(status_bytes, 70000)

    def test_sixteen_lights_fifteen_orphans_and_maximum_house_wrapper(self):
        clock = ManualClock(wall=253402300799.9999)
        configs = (config("pendant", 1, adapter="pendant"),) + tuple(
            config(f"light-{index:018d}", index + 2) for index in range(15))
        registry = LightRegistry(configs, lambda cfg: MemoryAdapter(cfg, clock=clock))
        playback = {entry.config.adapter.light: Playback(settings(entry.config.adapter.light)) for entry in registry}
        targets = {"pendant": {"source": "self"}, **{f"orphan-{index:017d}": {"source": "self"} for index in range(15)}}
        library = LibraryView(MAX_REVISION, False, {"scene-000000000000000000": recipe()},
                              frozenset(("scene-000000000000000000",)),
                              {"scene-000000000000000000": targets}, {light: True for light in playback})
        house = House(registry, playback, lambda: library, clock=clock)
        for entry in registry:
            entry.adapter.refresh("health", context=DispatchContext(entry.adapter.clock().mono + 2, lambda: True))
        reply = house.start(dict(contract_version=3, program="scene-000000000000000000"), deadline=3)
        self.assertEqual(len(reply.body["results"]), 31)
        self.assertEqual(len(house.status()["members"]), 1)
        # A conservative escaped house envelope bound: 16 members with longest
        # reason/state and 31 result entries at 24-character LightId maxima.
        status = dict(contract_version=3, library_revision=MAX_REVISION, library_pending=False, running=False,
                      run="f"*32, program="s"*24, started_at=253402300799.9999,
                      run_library_revision=MAX_REVISION,
                      members=[dict(light="l"*24, state="detached", reason="device-unreachable") for _ in range(16)])
        wrapper = dict(contract_version=3, status=status,
                       results=[dict(light="l"*24, outcome="accepted", reason="device-unreachable") for _ in range(31)])
        self.assertEqual(len(canonical_bytes(wrapper)), 4407)
        self.assertLess(len(canonical_bytes(reply.body)), len(canonical_bytes(wrapper)))


if __name__ == "__main__":
    unittest.main()
