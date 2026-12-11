"""A13 conditional light Start: the v3 fake (APIv3) and the real runtime.

Loopback-only, synthetic devices, deterministic clocks. Interleavings are
injected at the controller-permit wait, which runs between the first compare
and the final step without the state lock held.
"""

from contextlib import contextmanager
from copy import deepcopy
import json
import threading
import unittest
from unittest.mock import patch

from service.api_v3 import AdapterError, encode_response
from service.lights import OTHER_PLAYBACK_KEYS, PENDANT_PLAYBACK_KEYS
from test_api_v3 import fake, request
import test_pendant_no_profile as no_profile
import test_v3_runtime_convergence as convergence


def expect(running, playing, program="rainbow"):
    return dict(running=running, playing=playing, program=program)


STOPPED, SCENE, EFFECT = expect(False, None), expect(True, "scene"), expect(True, "effect")
STALE = (409, {"error": "stale"})
BAD = (400, {"error": "bad-request"})


class FakeA13(unittest.TestCase):
    """The v3 fake: APIv3 with in-memory devices and its synthetic timers."""

    def setUp(self):
        self.runtime = fake.Runtime()
        self.addCleanup(self.runtime.close)
        self.api = self.runtime.api
        self.counters = {}

    def post(self, path, *, client="0123456789abcdef", counter=None, **value):
        if counter is None:
            counter = self.counters.get(client, 0) + 1
        self.counters[client] = max(self.counters.get(client, 0), counter)
        return self.runtime.handle(request(path, dict(contract_version=3, **value), counter=counter, client=client))

    def start(self, light="strip", playback=None, **kwargs):
        if playback is not None:
            kwargs["expect_playback"] = playback
        return self.post("/api/start", light=light, **kwargs)

    def ok(self, path, **value):
        code, body = self.post(path, **value)
        self.assertEqual(code, 200, (path, body))
        return body

    def control(self, value):
        self.assertEqual(self.runtime.handle(request("/__fake/control", value, counter=None)), (200, {"ok": True}))

    def writes(self, light, since):
        return [e["operation"] for e in self.runtime.capture()["events"]
                if e["light"] == light and e["operation"] != "read" and e["at"] >= since]

    def snapshot(self):
        with self.api.lock:
            return deepcopy((self.api.playbacks, self.api.phase_at, self.api.generations, self.api.run_epochs,
                             self.api.intents, self.api.house.status(), self.api._view(), self.runtime.timer_looks,
                             {e.config.adapter.light: e.adapter.read_frame() for e in self.runtime.registry
                              if e.config.adapter.light != "pendant" and not e.config.adapter.listed_only}))

    @contextmanager
    def between(self, action):
        """Run `action` once, after the first compare and before the final step."""
        original, fired = self.api._controller_permit, []

        @contextmanager
        def wrapper(*args, **kwargs):
            if not fired:
                fired.append(True)
                action()
            with original(*args, **kwargs):
                yield

        with patch.object(self.api, "_controller_permit", wrapper):
            yield
        self.assertEqual(fired, [True])

    def house_strip(self, **settings):
        self.ok("/api/scenes/target", id="rainbow", light="strip", target={"source": "self"})
        if settings:
            self.ok("/api/settings", light="strip", **settings)
        self.ok("/api/house/start", program="rainbow")
        self.assertTrue(self.api.house._owned("strip"))
        self.assertEqual(self.api.playbacks["strip"]["playing"], "scene")

    # acceptance
    def test_equal_tuple_is_accepted_for_pendant_and_another_light(self):
        for light in ("pendant", "strip"):
            with self.subTest(light=light):
                self.assertEqual(self.start(light, STOPPED)[0], 200)
                self.assertTrue(self.api.playbacks[light]["running"])
                self.assertEqual(self.start(light, SCENE)[0], 200)
                self.assertTrue(self.api.playbacks[light]["running"])
        # The pendant's normalization adds no status field.
        self.assertNotIn("playing", self.api.playbacks["pendant"])
        self.assertEqual(self.start("pendant", EFFECT), STALE)
        status = self.api.status()
        self.assertEqual(set(status["lights"][0]["playback"]), PENDANT_PLAYBACK_KEYS)
        self.assertEqual(set(next(l for l in status["lights"] if l["id"] == "strip")["playback"]), OTHER_PLAYBACK_KEYS)
        self.ok("/api/stop", look="off")
        self.assertEqual(self.start("pendant", SCENE), STALE)
        self.assertEqual(self.start("pendant", STOPPED)[0], 200)

    # mismatch with valid tuples only
    def test_valid_mismatches_are_stale_without_any_effect(self):
        self.house_strip(duration=15)
        self.assertIn("strip", self.api.intents)
        self.assertIsNotNone(self.api.playbacks["strip"]["ends_at"])
        for playback in (STOPPED, EFFECT, expect(True, "scene", "sea")):
            with self.subTest(playback=playback):
                before, capture = self.snapshot(), self.runtime.capture()
                self.assertEqual(self.start("strip", playback), STALE)
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(self.runtime.capture(), capture)
        self.assertTrue(self.api.house._owned("strip"))
        before, capture = self.snapshot(), self.runtime.capture()
        self.assertFalse(self.api.playbacks["panels"]["running"])
        self.assertEqual(self.start("panels", SCENE), STALE)
        self.assertEqual((self.snapshot(), self.runtime.capture()), (before, capture))

    # ends
    def test_timer_end_between_read_and_start_is_stale_and_keeps_its_look(self):
        self.ok("/api/settings", light="strip", duration=15)
        self.ok("/api/start", light="strip")
        self.assertTrue(self.api.status()["lights"][-2]["playback"]["running"])  # the client's read
        self.runtime.advance(15 * 60)
        ended = self.api.playbacks["strip"]["last_end"]
        self.assertEqual((ended["reason"], ended["look"]), ("timer", "default"))
        self.assertEqual(self.writes("strip", self.runtime.clock().mono), ["colour"])  # the look was sent
        before, capture = self.snapshot(), self.runtime.capture()
        self.assertEqual(self.start("strip", SCENE), STALE)
        self.assertEqual((self.snapshot(), self.runtime.capture()), (before, capture))

    def due_during_preparation(self, refusal=None):
        """Inside the first preflight, the timer becomes due (within the deadline)."""
        original, fired = self.api.preflight, []

        def preflight(light, **kwargs):
            if kwargs.get("scene") and not fired:
                fired.append(True)
                self.runtime.clock.advance(1.5)
                if refusal:
                    raise AdapterError(refusal)
            return original(light, **kwargs)
        return patch.object(self.api, "preflight", preflight)

    def test_timer_end_due_during_preparation_is_stale_and_keeps_its_effects(self):
        for refusal in (None, "device-unreachable"):
            with self.subTest(refusal=refusal):
                self.control(dict(action="reset"))
                self.api, self.counters = self.runtime.api, {}
                self.ok("/api/settings", light="strip", duration=1)
                self.ok("/api/start", light="strip")
                self.runtime.advance(59)
                self.assertTrue(self.api.playbacks["strip"]["running"])  # the client's read
                self.assertEqual(self.writes("strip", 0), [])
                with self.due_during_preparation(refusal):
                    self.assertEqual(self.start("strip", SCENE), STALE)
                p = self.api.playbacks["strip"]
                self.assertFalse(p["running"])
                self.assertEqual((p["last_end"]["reason"], p["last_end"]["look"]), ("timer", "default"))
                self.assertEqual(self.runtime.timer_looks, [])
                self.assertEqual(self.writes("strip", 0), ["colour"])  # its look, once, after the reply

    # concurrency
    def test_two_clients_expecting_stopped_give_exactly_one_acceptance(self):
        inner = []
        with self.between(lambda: inner.append(self.start("strip", STOPPED, client="fedcba9876543210"))):
            outer = self.start("strip", STOPPED)
        self.assertEqual(inner[0][0], 200)
        self.assertEqual(outer, STALE)
        self.assertTrue(self.api.playbacks["strip"]["running"])

    def test_two_threads_expecting_stopped_give_exactly_one_acceptance(self):
        barrier, original = threading.Barrier(2, timeout=5), self.api._controller_permit

        @contextmanager
        def wrapper(*args, **kwargs):
            barrier.wait()  # both have passed the first compare
            with original(*args, **kwargs):
                yield

        results = {}

        def client(name):
            results[name] = self.runtime.api.handle(request("/api/start", dict(
                contract_version=3, light="strip", expect_playback=STOPPED), counter=1, client=name))

        with patch.object(self.api, "_controller_permit", wrapper):
            threads = [threading.Thread(target=client, args=(name,), daemon=True)
                       for name in ("0123456789abcdef", "fedcba9876543210")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        codes = sorted(code for code, _ in results.values())
        self.assertEqual(codes.count(200), 1, results)
        # The loser is the final-step stale, or a coalesced waiter refused
        # before admission (existing rule) when the winner had not committed.
        loser = next(value for value in results.values() if value[0] != 200)
        self.assertIn(loser, (STALE, (503, {"error": "deadline-exceeded"})))

    def test_two_clients_expecting_the_same_running_tuple_may_both_be_accepted(self):
        self.ok("/api/start", light="strip")
        inner = []
        with self.between(lambda: inner.append(self.start("strip", SCENE, client="fedcba9876543210"))):
            outer = self.start("strip", SCENE)
        self.assertEqual((inner[0][0], outer[0]), (200, 200))

    def test_settings_or_house_action_leaving_a_different_tuple_is_stale(self):
        cases = (("settings", lambda: self.ok("/api/settings", light="strip", program="sea"), STOPPED),
                 ("house", lambda: self.ok("/api/house/start", program="rainbow"), STOPPED),
                 ("house-stop", lambda: self.ok("/api/house/stop", look="off"), SCENE))
        for name, action, playback in cases:
            with self.subTest(action=name):
                self.control(dict(action="reset"))
                self.api, self.counters = self.runtime.api, {}
                self.ok("/api/scenes/target", id="rainbow", light="strip", target={"source": "self"})
                if name == "house-stop":
                    self.ok("/api/house/start", program="rainbow")
                with self.between(action):
                    before = self.snapshot()
                    self.assertEqual(self.start("strip", playback), STALE)
                    # Only the interleaved action changed state.
                    self.assertNotEqual(self.snapshot(), before)
                self.assertNotEqual(self.api._playback_tuple("strip"),
                                    (playback["running"], playback["playing"], playback["program"]))

    def test_tuple_preserving_changes_and_away_and_back_are_not_stale(self):
        def away_and_back():
            self.ok("/api/settings", light="strip", program="sea")
            self.ok("/api/settings", light="strip", program="rainbow")
        cases = (("brightness", lambda: self.ok("/api/settings", light="strip", brightness=40), SCENE),
                 ("house-restart", lambda: self.ok("/api/house/start", program="rainbow"), SCENE),
                 ("away-and-back", away_and_back, STOPPED))
        for name, action, playback in cases:
            with self.subTest(action=name):
                self.control(dict(action="reset"))
                self.api, self.counters = self.runtime.api, {}
                if playback is SCENE:
                    self.house_strip()
                with self.between(action):
                    self.assertEqual(self.start("strip", playback)[0], 200)
                self.assertTrue(self.api.playbacks["strip"]["running"])

    # precedence and counters
    def test_mismatch_beats_set_c_and_equality_proceeds_to_it(self):
        self.control(dict(action="fault", light="strip", kind="offline"))
        unconditional = self.start("strip")
        self.assertNotEqual(unconditional[0], 200)
        self.assertEqual(self.start("strip", SCENE), STALE)
        self.assertEqual(self.start("strip", STOPPED), unconditional)

    def test_mismatch_beats_an_admission_refusal(self):
        # A coalesced or expired controller wait is a set-C refusal prepared
        # before the final step; it still compares first.
        for change, expected in ((True, STALE), (False, (503, {"error": "deadline-exceeded"}))):
            with self.subTest(change=change):
                self.control(dict(action="reset"))
                self.api, self.counters, fired = self.runtime.api, {}, []

                @contextmanager
                def refused(*args, **kwargs):
                    if not fired:
                        fired.append(True)
                        if change:
                            self.assertEqual(self.start("strip", client="fedcba9876543210")[0], 200)
                        raise AdapterError("deadline-exceeded")
                    yield

                with patch.object(self.api, "_controller_permit", refused):
                    self.assertEqual(self.start("strip", STOPPED), expected)
                self.assertEqual(fired, [True])
                self.assertEqual(self.api.playbacks["strip"]["running"], change)

    def test_counter_is_consumed_on_mismatch_and_on_equality_with_set_c(self):
        client = "00000000000000aa"
        self.assertEqual(self.start("strip", SCENE, client=client, counter=5), STALE)
        self.assertEqual(self.start("strip", client=client, counter=5), STALE)  # ledger only
        self.assertEqual(self.start("strip", client=client, counter=6)[0], 200)
        self.ok("/api/stop", light="strip", look="off", client=client, counter=7)
        self.control(dict(action="fault", light="strip", kind="offline"))
        refused = self.start("strip", STOPPED, client=client, counter=8)
        self.assertNotIn(refused[0], (200, 409))
        self.control(dict(action="fault", light="strip", kind="none"))
        self.assertEqual(self.start("strip", client=client, counter=8), STALE)  # ledger only
        self.assertEqual(self.start("strip", client=client, counter=9)[0], 200)

    def test_listed_only_and_hidden_selection_keep_their_400(self):
        self.assertEqual(self.start("strip-listed", SCENE), (400, {"error": "listed-only"}))
        self.assertEqual(self.start("strip-listed", STOPPED), (400, {"error": "listed-only"}))
        self.ok("/api/scenes/hide", id="sea")
        with self.api.lock:  # a retained hidden selection on a stopped light
            self.api.playbacks["strip"]["settings"]["program"] = "sea"
        before = self.snapshot()
        self.assertEqual(self.start("strip", expect(False, None, "sea")), BAD)
        self.assertEqual(self.start("strip", STOPPED), STALE)  # the first compare precedes it
        self.assertEqual(self.snapshot(), before)

    # effects
    def test_independent_effect_compares_with_its_retained_program(self):
        self.ok("/api/effects/play", light="strip", effect="wled:0")
        self.assertEqual(self.api.playbacks["strip"]["playing"], "effect")
        self.assertEqual(self.start("strip", SCENE), STALE)
        self.assertEqual(self.start("strip", EFFECT)[0], 200)
        self.assertEqual(self.api.playbacks["strip"]["playing"], "scene")

    def test_mapped_effect_compares_as_scene(self):
        self.ok("/api/scenes/target", id="rainbow", light="strip", target={"source": "effect", "effect": "wled:0"})
        self.ok("/api/start", light="strip")
        self.assertEqual(self.api.playbacks["strip"]["now"]["sent"]["effect"]["id"], "wled:0")
        self.assertEqual(self.start("strip", EFFECT), STALE)
        self.assertEqual(self.start("strip", SCENE)[0], 200)

    # compatibility
    def test_absent_key_is_byte_identical_to_an_equal_conditional_start(self):
        other = fake.Runtime()
        self.addCleanup(other.close)
        steps = (("strip", STOPPED), ("strip", SCENE), ("pendant", STOPPED), ("area", STOPPED))
        for counter, (light, playback) in enumerate(steps, 1):
            plain = self.runtime.handle(request("/api/start", dict(contract_version=3, light=light), counter=counter))
            conditional = other.handle(request("/api/start", dict(contract_version=3, light=light,
                                                                  expect_playback=playback), counter=counter))
            self.assertEqual(plain[0], 200)
            self.assertEqual(encode_response(plain[1]), encode_response(conditional[1]))
            self.assertEqual(self.runtime.capture(), other.capture())

    def test_every_malformed_shape_is_bad_request(self):
        shapes = [None, [], "scene", 1, True, {}, dict(running=False, playing=None),
                  dict(STOPPED, extra=1), dict(running=False, program="rainbow"),
                  expect(0, None), expect(1, "scene"), expect("true", "scene"), expect(None, None),
                  expect(True, "Scene"), expect(True, 1), expect(False, False), expect(True, ["scene"]),
                  expect(True, {"scene": 1}), expect(False, None, None), expect(False, None, ""),
                  expect(False, None, "Rainbow"), expect(False, None, "x" * 25), expect(False, None, 1),
                  expect(False, None, ["rainbow"]), expect(False, "scene"), expect(False, "effect"),
                  expect(True, None)]
        before, capture = self.snapshot(), self.runtime.capture()
        for shape in shapes:
            with self.subTest(shape=shape):
                self.assertEqual(self.post("/api/start", light="strip", expect_playback=shape), BAD)
        self.assertEqual((self.snapshot(), self.runtime.capture()), (before, capture))

    def test_key_on_other_routes_and_unversioned_or_v2_start_is_bad_request(self):
        for path, value in (("/api/stop", dict(light="strip", look="off")),
                            ("/api/settings", dict(light="strip", brightness=40)),
                            ("/api/effects/play", dict(light="strip", effect="wled:0")),
                            ("/api/house/start", dict(program="rainbow")),
                            ("/api/house/stop", dict(look="off")),
                            ("/api/pairing/start", dict(light="area")),
                            ("/api/scenes/hide", dict(id="sea")),
                            ("/api/lights/participation", dict(light="strip", enabled=True))):
            with self.subTest(path=path):
                self.assertEqual(self.post(path, expect_playback=STOPPED, **value), BAD)
        self.assertEqual(self.runtime.handle(request("/api/start", dict(expect_playback=STOPPED), counter=None)), BAD)
        self.assertEqual(self.runtime.handle(request("/api/start", dict(light="strip", expect_playback=STOPPED),
                                                     counter=50)), BAD)
        self.assertEqual(self.runtime.handle(request("/api/start", dict(contract_version=2, light="strip",
                                                     expect_playback=STOPPED), counter=51)), BAD)
        self.assertFalse(self.api.playbacks["strip"]["running"])

    def test_small_action_body_limit_is_unchanged(self):
        body = json.dumps(dict(contract_version=3, light="strip", expect_playback=STOPPED), separators=(",", ":"))
        for size, result in ((1024, 200), (1025, (400, {"error": "size-limit"}))):
            with self.subTest(size=size):
                raw = ("{" + " " * (size - len(body)) + body[1:]).encode()
                self.assertEqual(len(raw), size)
                reply = self.runtime.handle(request("/api/start", raw=raw, counter=size))
                self.assertEqual(reply[0] if result == 200 else reply, result)

    # fencing and routes
    def test_accepted_conditional_start_is_superseded_like_any_start(self):
        self.assertEqual(self.start("strip", STOPPED, counter=10)[0], 200)
        generation = self.api.generations["strip"]
        self.assertEqual(self.api.intents["strip"]["generation"], generation)
        self.assertEqual(self.start("strip", counter=11)[0], 200)
        self.assertGreater(self.api.generations["strip"], generation)
        self.assertEqual(self.api.intents["strip"]["generation"], self.api.generations["strip"])
        self.ok("/api/stop", light="strip", look="off", counter=12)
        self.assertFalse(self.api.playbacks["strip"]["running"])
        self.assertNotIn("strip", self.api.intents)
        self.assertEqual(self.start("strip", STOPPED, counter=10), STALE)  # the lower operation stays fenced

    def test_committed_library_repair_racing_preparation_is_caught_at_the_final_step(self):
        scene = dict(name="Reference", kind="still", colours=[{"ct": 370}, {"ct": 455}], tempo=None,
                     bri=50, transition=0, plays="loop", direction="forward")
        code, created = self.post("/api/scenes/create", scene=scene, expect=0)
        self.assertEqual(code, 201)
        own = created["id"]
        self.ok("/api/settings", light="strip", program=own)
        revision = self.api._view()["library_revision"]
        delete = lambda: self.ok("/api/scenes/delete", id=own, expect=revision, client="fedcba9876543210")
        with self.between(delete):
            self.assertEqual(self.start("strip", expect(False, None, own)), STALE)
        self.assertEqual(self.api.playbacks["strip"]["settings"]["program"], "rainbow")
        self.assertFalse(self.api.playbacks["strip"]["running"])

    def test_checks_and_precedence_hold_on_direct_ha_and_fallback_routes(self):
        for route in ("direct", "home-assistant", "fallback"):
            with self.subTest(route=route):
                self.control(dict(action="reset"))
                self.api, self.counters = self.runtime.api, {}
                if route == "home-assistant":
                    self.ok("/api/lights/connection", light="strip", mode="home-assistant")
                elif route == "fallback":
                    self.ok("/api/lights/connection", light="strip", mode="direct", fallback=True)
                    self.control(dict(action="fault", light="strip", kind="active-fallback"))
                active = next(l for l in self.api.status()["lights"] if l["id"] == "strip")["connection"]["active"]
                self.assertEqual(active, "direct" if route == "direct" else "home-assistant")
                self.assertEqual(self.start("strip", SCENE), STALE)
                self.assertEqual(self.start("strip", STOPPED)[0], 200)
                self.assertEqual(self.start("strip", STOPPED), STALE)
                self.assertEqual(self.start("strip", SCENE)[0], 200)
                self.ok("/api/stop", light="strip", look="off")
                self.control(dict(action="fault", light="strip", kind="sync-unknown"))
                refused = self.start("strip")
                self.assertNotEqual(refused[0], 200)
                self.assertEqual(self.start("strip", SCENE), STALE)
                self.assertEqual(self.start("strip", STOPPED), refused)


class RuntimeA13(unittest.TestCase):
    """The real Runtime/RuntimeAPI with a no-profile pendant on fake MQTT."""
    setUp = convergence.RuntimeConvergence.setUp
    runtime = convergence.RuntimeConvergence.runtime
    post = convergence.RuntimeConvergence.post
    pendant_runtime = convergence.RuntimeConvergence.pendant_runtime
    paint_no_profile_frames = convergence.RuntimeConvergence.paint_no_profile_frames
    playing = no_profile.NoProfilePendant.playing
    command = no_profile.NoProfilePendant.command

    def bounded(self, call):
        """Run a request on its own thread: a deadlock fails instead of hanging."""
        result = []
        thread = threading.Thread(target=lambda: result.append(call()), daemon=True)
        thread.start()
        thread.join(10)
        self.assertFalse(thread.is_alive(), "A13 final step deadlocked")
        return result[0]

    def during_preparation(self, runtime, action):
        original, fired = runtime.api.preflight, []

        def preflight(light, **kwargs):
            if kwargs.get("scene") and not fired:
                fired.append(True)
                action()
            return original(light, **kwargs)
        return patch.object(runtime.api, "preflight", preflight)

    def test_runtime_final_step_settles_due_timer_without_io(self):
        runtime, adapter, client = self.playing()
        self.assertEqual(self.post(runtime, "/api/settings", duration=1)[0], 200)
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        ends = runtime.api.playbacks["pendant"]["ends_at"]
        while self.clock().wall < ends - 2:  # keep painting, and health fresh, until near the end
            self.paint_no_profile_frames(runtime, adapter, client, 1)
        self.clock.advance(ends - 1 - self.clock().wall)
        self.assertEqual(adapter.truth().state, "ready")
        self.assertTrue(runtime.api.playbacks["pendant"]["running"])
        before = len(client.calls)
        # Becomes due during preparation, within the request's three-second deadline.
        with self.during_preparation(runtime, lambda: self.clock.advance(1.5)):
            reply = self.bounded(lambda: self.post(runtime, "/api/start", expect_playback=SCENE))
        self.assertEqual(reply, STALE)
        self.assertEqual(len(client.calls), before)  # no transport call in the final step
        p = runtime.api.playbacks["pendant"]
        self.assertFalse(p["running"])
        self.assertEqual((p["last_end"]["reason"], p["last_end"]["look"]), ("timer", "default"))
        self.assertEqual(runtime.api.intents["pendant"]["timer_look"], "default")  # its look keeps its path

    def test_runtime_final_step_merges_received_foreign_ends(self):
        for source in ("no-profile-set", "on-foreign"):
            with self.subTest(source=source):
                runtime, adapter, client = self.playing()
                self.clock.advance(1.5)  # outside the own-output window
                inject = ((lambda: self.command(adapter, client, dict(state="OFF"))) if source == "no-profile-set"
                          else (lambda: runtime.foreign("pendant")))
                before = len(client.calls)
                with self.during_preparation(runtime, inject):
                    reply = self.bounded(lambda: self.post(runtime, "/api/start", expect_playback=SCENE))
                self.assertEqual(reply, STALE)
                self.assertEqual(len(client.calls), before)
                ended = runtime.api.playbacks["pendant"]["last_end"]
                self.assertFalse(runtime.api.playbacks["pendant"]["running"])
                self.assertEqual((ended["reason"], ended["look"]), ("foreign", "none"))
                self.assertTrue(runtime.events.empty())
                self.assertFalse(adapter._foreign_frame_pending)

    def test_runtime_equal_conditional_start_and_unchanged_absent_key(self):
        runtime, adapter, client = self.playing()
        self.assertEqual(self.post(runtime, "/api/start", expect_playback=SCENE)[0], 200)
        self.assertEqual(self.post(runtime, "/api/stop", look="off")[0], 200)
        self.assertEqual(self.post(runtime, "/api/start", expect_playback=SCENE), STALE)
        self.assertEqual(self.post(runtime, "/api/start", expect_playback=EFFECT), STALE)
        self.assertEqual(self.post(runtime, "/api/start", expect_playback=STOPPED)[0], 200)
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        self.assertNotIn("playing", runtime.api.status())


if __name__ == "__main__":
    unittest.main()
