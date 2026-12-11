"""A13 conditional light Start: the v3 fake (APIv3) and the real runtime.

Loopback-only, synthetic devices, deterministic clocks. Interleavings are
injected at the controller-permit wait, which runs between the first compare
and the final step without the state lock held.
"""

from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
import time
import threading
import unittest
from unittest.mock import patch

from service.adapters.base import DispatchContext
from service.api_v3 import AdapterError, encode_response
from service.lights import OTHER_PLAYBACK_KEYS, PENDANT_PLAYBACK_KEYS
from test_api_v3 import fake, request
import test_hue_stream as hue_stream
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

    def due_during_preparation(self, refusal=None, *, call=1):
        """Inside the call-th Start preflight (1: admission, 2: after it), the
        timer becomes due (within the deadline); that preflight may refuse."""
        original, calls = self.api.preflight, []

        def preflight(light, **kwargs):
            if kwargs.get("scene"):
                calls.append(True)
                if len(calls) == call:
                    self.runtime.clock.advance(1.5)
                    if refusal:
                        raise AdapterError(refusal)
            return original(light, **kwargs)
        return patch.object(self.api, "preflight", preflight)

    def test_timer_end_due_during_preparation_is_stale_and_keeps_its_effects(self):
        # A refusal prepared after admission is held for the final step, which
        # settles the due timer: the mismatch wins. An admission refusal is
        # returned before the final step and settles nothing (see below).
        for refusal, call in ((None, 1), (None, 2), ("device-unreachable", 2)):
            with self.subTest(refusal=refusal, call=call):
                self.control(dict(action="reset"))
                self.api, self.counters = self.runtime.api, {}
                self.ok("/api/settings", light="strip", duration=1)
                self.ok("/api/start", light="strip")
                self.runtime.advance(59)
                self.assertTrue(self.api.playbacks["strip"]["running"])  # the client's read
                self.assertEqual(self.writes("strip", 0), [])
                with self.due_during_preparation(refusal, call=call):
                    self.assertEqual(self.start("strip", SCENE), STALE)
                p = self.api.playbacks["strip"]
                self.assertFalse(p["running"])
                self.assertEqual((p["last_end"]["reason"], p["last_end"]["look"]), ("timer", "default"))
                # Its look keeps its own path: queued, never sent on the reply.
                self.assertEqual(len(self.runtime.timer_looks), 1)
                self.assertEqual(self.writes("strip", 0), [])
                self.runtime.timers()  # the next tick
                self.assertEqual(self.runtime.timer_looks, [])
                self.assertEqual(self.writes("strip", 0), ["colour"])  # once, at the next tick

    def test_a_deadline_spent_before_the_final_step_settles_nothing(self):
        self.ok("/api/settings", light="strip", duration=1)
        self.ok("/api/start", light="strip")
        self.runtime.advance(59)
        original, calls = self.api.preflight, []

        def preflight(light, **kwargs):
            if kwargs.get("scene"):
                calls.append(True)
                if len(calls) == 2:  # after admission: the timer falls due, then the deadline passes
                    self.runtime.clock.advance(3.1)
            return original(light, **kwargs)

        with patch.object(self.api, "preflight", preflight):
            self.assertEqual(self.start("strip", SCENE), (503, {"error": "deadline-exceeded"}))
        self.assertTrue(self.api.playbacks["strip"]["running"])  # due, left to maintenance
        self.assertEqual((self.runtime.timer_looks, self.writes("strip", 0)), ([], []))
        self.runtime.timers()  # the next tick
        self.assertEqual(self.api.playbacks["strip"]["last_end"]["reason"], "timer")

    def test_admission_refusal_with_a_due_timer_settles_nothing(self):
        self.ok("/api/settings", light="strip", duration=1)
        self.ok("/api/start", light="strip")
        self.runtime.advance(59)
        with self.due_during_preparation("device-unreachable", call=1):
            self.assertEqual(self.start("strip", SCENE), (503, {"error": "device-unreachable"}))
        self.assertTrue(self.api.playbacks["strip"]["running"])  # due, but left to its own timer path
        self.assertEqual((self.runtime.timer_looks, self.writes("strip", 0)), ([], []))
        self.runtime.timers()  # the next tick
        p = self.api.playbacks["strip"]
        self.assertEqual((p["running"], p["last_end"]["reason"]), (False, "timer"))
        self.assertEqual(self.writes("strip", 0), ["colour"])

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
        # Conditional waiters never coalesce: the loser waits its turn and is
        # stale at its final step.
        loser = next(value for value in results.values() if value[0] != 200)
        self.assertEqual(loser, STALE)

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
                expected = []

                def interleaved(action=action):
                    action()
                    expected.append((self.snapshot(), self.runtime.capture()))  # after it, before the final step

                with self.between(interleaved):
                    self.assertEqual(self.api.handle(request("/api/start", dict(
                        contract_version=3, light="strip", expect_playback=playback), counter=1,
                        client="0000000000000abc")), STALE)
                # Exactly the interleaved action's state: the refusal changed nothing.
                self.assertEqual((self.snapshot(), self.runtime.capture()), expected[0])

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

    def test_a_refusal_before_the_final_step_compares_once_and_settles_nothing(self):
        # A coalesced or expired controller wait refuses before the final step:
        # that refusal follows the first comparison only, and settles nothing.
        refused = (503, {"error": "deadline-exceeded"})
        for case in ("unchanged", "changed", "timer-due"):
            with self.subTest(case=case):
                self.control(dict(action="reset"))
                self.api, self.counters, fired = self.runtime.api, {}, []
                if case == "timer-due":
                    self.ok("/api/settings", light="strip", duration=1)
                    self.ok("/api/start", light="strip")
                    self.runtime.advance(59)
                playback = SCENE if case == "timer-due" else STOPPED

                @contextmanager
                def wait(*args, **kwargs):
                    if not fired:
                        fired.append(True)
                        if case == "changed":
                            self.assertEqual(self.start("strip", client="fedcba9876543210")[0], 200)
                        elif case == "timer-due":
                            self.runtime.clock.advance(1.5)
                        raise AdapterError("deadline-exceeded")
                    yield

                before = self.snapshot()
                with patch.object(self.api, "_controller_permit", wait):
                    self.assertEqual(self.start("strip", playback), refused)
                self.assertEqual(fired, [True])
                self.assertEqual(self.api.playbacks["strip"]["running"], case != "unchanged")
                if case == "timer-due":
                    self.assertEqual(self.snapshot(), before)  # the due timer was not settled
                    self.runtime.timers()  # the next tick
                    self.assertEqual(self.api.playbacks["strip"]["last_end"]["reason"], "timer")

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
    # Frozen from the pre-A13 tree (7a6448d): (code, sha256 of the encoded body,
    # sha256 of the fake capture) for each absent-key exchange below.
    ABSENT_KEY_BASELINE = (
        (200, "fd0aa49aa895ab8178271b9e09c325c1a7b684029a9af0f4fb04d942f03c6ad4",
         "9fd7d937ca188b9c3339206583f5951f305f44687ae041100d8524732d8399c9"),
        (200, "728d31c47542bce0357f6c9787740d6a5c4998a8d56c0ebe77b39902b9ed3b87",
         "9fd7d937ca188b9c3339206583f5951f305f44687ae041100d8524732d8399c9"),
        (200, "a59d21654555257be465a7cd39a6b3fc507efd2dab7a5af882ebe3618490af92",
         "9fd7d937ca188b9c3339206583f5951f305f44687ae041100d8524732d8399c9"),
        (200, "5982cb887dcc7e0cbc49df34335403f8355b680072828e02c1a5aa0f32f69786",
         "9fd7d937ca188b9c3339206583f5951f305f44687ae041100d8524732d8399c9"),
        (200, "2eb8fedd5b0d12e179a856051e93b3c916a028e7aa6888324636552d4e155fe8",
         "9fd7d937ca188b9c3339206583f5951f305f44687ae041100d8524732d8399c9"),
        (200, "a488deff69c9b63b16b1a0db27d2436792d36205ef89be83cfdb208cf2069dfb",
         "9fd7d937ca188b9c3339206583f5951f305f44687ae041100d8524732d8399c9"),
        (400, "f0b65abcde5089549adc9a53e2b9e0781ccfb3559f3fcc2f628c0b40ea32020e",
         "9fd7d937ca188b9c3339206583f5951f305f44687ae041100d8524732d8399c9"),
        (200, "cde9be79468e2f38d6df6e9c0c2d3c519f0d2517130d483dea5f79bf11ce3c10",
         "39a87005d9718c4780d0523aa6b387a3b2c63f5c2386f84c849e0fb6651b0e15"),
        # Pre-existing: a non-string light is 500 internal without the key.
        *((500, "8acd0d1a380c34d55a6170f3c247776bdc73f79594bc557399aead5bb6e38f9b",
           "39a87005d9718c4780d0523aa6b387a3b2c63f5c2386f84c849e0fb6651b0e15"),) * 4)

    def test_absent_key_matches_the_frozen_pre_a13_baseline(self):
        steps = (("/api/start", dict(contract_version=3, light="strip"), None),
                 ("/api/start", dict(contract_version=3, light="strip"), None),
                 ("/api/start", dict(contract_version=3, light="pendant"), None),
                 ("/api/start", dict(contract_version=3, light="area"), None),
                 ("/api/start", None, b"{}"),
                 ("/api/start", None, b""),
                 ("/api/start", dict(contract_version=3, light="panels-listed"), None),
                 ("/api/stop", dict(contract_version=3, light="strip", look="off"), None),
                 ("/api/start", dict(contract_version=3, light=[]), None),
                 ("/api/start", dict(contract_version=3, light={}), None),
                 ("/api/stop", dict(contract_version=3, light=[], look="off"), None),
                 ("/api/effects/play", dict(contract_version=3, light=[], effect="wled:0"), None))
        self.assertEqual(len(steps), len(self.ABSENT_KEY_BASELINE))
        for counter, ((path, value, raw), expected) in enumerate(zip(steps, self.ABSENT_KEY_BASELINE), 1):
            with self.subTest(step=counter):
                self.runtime.clock.advance(1.25)
                # The producer API itself (the fake's HTTP wrapper adds nothing here).
                handle = self.api.handle if isinstance((value or {}).get("light"), (list, dict)) else self.runtime.handle
                code, body = handle(request(path, value, counter=counter) if raw is None
                                    else request(path, raw=raw, counter=counter))
                capture = json.dumps(self.runtime.capture(), sort_keys=True).encode()
                self.assertEqual((code, hashlib.sha256(encode_response(body)).hexdigest(),
                                  hashlib.sha256(capture).hexdigest()), expected)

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


    # gate g1028i round 1 regressions
    def mapped_strip(self, **settings):
        self.ok("/api/scenes/target", id="rainbow", light="strip", target={"source": "effect", "effect": "wled:0"})
        if settings:
            self.ok("/api/settings", light="strip", **settings)

    # gate g1028i round 2: a conditional Start equals an unconditional one plus the checks
    def mapped_house_strip(self, runtime):
        def post(path, counter, **value):
            reply = runtime.handle(request(path, dict(contract_version=3, **value), counter=counter, client="00000000000000c3"))
            self.assertIn(reply[0], (200, 201), (path, reply))
        post("/api/scenes/target", 1, id="rainbow", light="strip", target={"source": "effect", "effect": "wled:0"})
        post("/api/house/start", 2, program="rainbow")
        self.assertTrue(runtime.api.house._owned("strip"))

    def outcome(self, runtime, conditional, patch_effect):
        adapter = runtime.registry.get("strip").adapter
        value = dict(contract_version=3, light="strip")
        if conditional:
            value["expect_playback"] = expect(True, "scene")
        with patch.object(adapter, "play_effect", patch_effect(runtime, adapter.play_effect)):
            reply = runtime.handle(request("/api/start", value, counter=1, client="00000000000000d4"))
        frame = runtime.api.handle(request("/api/lights/strip/frame"))
        with runtime.api.lock:
            state = deepcopy((runtime.api.playbacks, runtime.api.phase_at, runtime.api.generations,
                              runtime.api.run_epochs, runtime.api.intents, runtime.api.house.status()))
        return encode_response(reply[1]), reply[0], encode_response(frame[1]), state, runtime.capture()

    def test_conditional_equals_unconditional_after_acceptance(self):
        def succeeds(runtime, original):
            return original

        def definite(runtime, original):
            return lambda *a, **k: fake.DispatchResult("not-sent", error="device-unreachable")

        def uncertain(runtime, original):
            return lambda *a, **k: fake.DispatchResult("uncertain", cancelled=True, quarantine_epoch=1,
                                                       error="ambiguous-command")

        def superseded(runtime, original):
            def play_effect(*args, **kwargs):
                with runtime.api.lock:  # a Stop's pre-admission commit during the send
                    runtime.api.clear("strip", runtime.clock(), "user", "off")
                return original(*args, **kwargs)
            return play_effect

        def settings(runtime, original):
            def play_effect(*args, **kwargs):
                # A settings change during the send (pre-existing, outside A13).
                reply = runtime.handle(request("/api/settings", dict(contract_version=3, light="strip", program="sea"),
                                               counter=1, client="00000000000000e7"))
                self.assertEqual(reply[0], 200)
                return original(*args, **kwargs)
            return play_effect

        def maintenance(runtime, original):
            def play_effect(*args, **kwargs):
                # The old timer ends during the renewal's send (pre-existing).
                runtime.clock.advance(1.25)
                runtime.timers()
                return original(*args, **kwargs)
            return play_effect

        for name, effect in (("succeeds", succeeds), ("definite-refusal", definite),
                             ("uncertain", uncertain), ("superseded", superseded),
                             ("settings-during-send", settings), ("maintenance-during-send", maintenance)):
            with self.subTest(case=name):
                results = []
                for conditional in (False, True):
                    runtime = fake.Runtime()
                    self.addCleanup(runtime.close)
                    runtime.api.house.run_id = lambda: "0" * 32  # both runtimes share one run id
                    self.mapped_house_strip(runtime)
                    if name == "maintenance-during-send":
                        reply = runtime.handle(request("/api/settings", dict(contract_version=3, light="strip",
                                                       duration=1), counter=3, client="00000000000000c3"))
                        self.assertEqual(reply[0], 200)
                        runtime.advance(59)  # the old timer ends one second into the renewal
                    results.append(self.outcome(runtime, conditional, effect))
                unconditional, conditional = results
                self.assertEqual(conditional, unconditional)
                if name == "definite-refusal":
                    self.assertEqual(unconditional[1], 503)

    def test_a_refused_conditional_start_never_drops_a_look(self):
        adapter, calls = self.runtime.registry.get("strip").adapter, []
        with patch.object(adapter, "check_start", lambda *, drop_look=True: calls.append(
                "check+drop" if drop_look else "check"), create=True), \
                patch.object(adapter, "drop_start_look", lambda: calls.append("drop"), create=True):
            self.control(dict(action="fault", light="strip", kind="deadline-exceeded"))
            for playback in (None, STOPPED):
                with self.subTest(conditional=playback is not None):
                    self.assertEqual(self.start("strip", playback), (503, {"error": "deadline-exceeded"}))
                    self.assertEqual(calls, [])  # neither reaches the ordinary preflight
            self.control(dict(action="fault", light="strip", kind="none"))
            # A controller-wait refusal: the unconditional Start had checked
            # (and dropped) before admission; the conditional one only checked.
            refused = (503, {"error": "deadline-exceeded"})
            for playback, expected in ((None, ["check+drop"]), (STOPPED, ["check"])):
                with self.subTest(admission=playback):
                    calls.clear()
                    with patch.object(self.api, "_controller_permit", side_effect=AdapterError("deadline-exceeded")):
                        self.assertEqual(self.start("strip", playback), refused)
                    self.assertEqual(calls, expected)
            calls.clear()  # changed while waiting: still that refusal, still no drop
            changed = lambda *a, **k: (self.ok("/api/settings", light="strip", program="sea"),
                                       (_ for _ in ()).throw(AdapterError("deadline-exceeded")))
            with patch.object(self.api, "_controller_permit", side_effect=changed):
                self.assertEqual(self.start("strip", STOPPED), refused)
            self.assertEqual(calls, ["check"])
            calls.clear()  # a refusal held for the final step, after a match: no drop
            original = self.api.preflight

            def preflight(light, **kwargs):
                result = original(light, **kwargs)
                if kwargs.get("scene") and len(calls) == 2:
                    raise AdapterError("device-unreachable")
                return result

            with patch.object(self.api, "preflight", preflight):
                self.assertEqual(self.start("strip", expect(False, None, "sea")), (503, {"error": "device-unreachable"}))
            self.assertEqual(calls, ["check", "check"])
            self.assertFalse(self.api.playbacks["strip"]["running"])

    def test_equal_conditional_start_succeeds_wherever_the_unconditional_one_does(self):
        for playback in (None, STOPPED):
            with self.subTest(conditional=playback is not None):
                self.control(dict(action="reset"))
                self.api, self.counters = self.runtime.api, {}
                original, fired = self.api.preflight, []

                def preflight(light, **kwargs):
                    if kwargs.get("scene") and not fired:
                        fired.append(True)
                        self.runtime.clock.advance(2.8)  # late, but within the 3 s deadline
                    return original(light, **kwargs)

                with patch.object(self.api, "preflight", preflight):
                    self.assertEqual(self.start("strip", playback)[0], 200)

    def test_a_deadline_refusal_before_the_final_step_compares_once(self):
        original, fired = self.api._execute_post, []

        def late(path, value, at, deadline):
            if not fired:
                fired.append(True)
                self.ok("/api/settings", light="strip", program="sea", client="fedcba9876543210")
                self.runtime.clock.advance(3)  # admitted, then the deadline passes
            return original(path, value, at, deadline)

        with patch.object(self.api, "_execute_post", late):
            self.assertEqual(self.start("strip", STOPPED), (503, {"error": "deadline-exceeded"}))
        self.assertEqual(fired, [True])
        self.assertFalse(self.api.playbacks["strip"]["running"])

    def test_malformed_conditional_envelope_precedes_listed_only(self):
        for shape in (None, expect(1, "scene"), [], "scene"):
            with self.subTest(shape=shape):
                self.assertEqual(self.start("strip-listed", shape) if shape is not None else
                                 self.post("/api/start", light="strip-listed", expect_playback=None), BAD)
        self.assertEqual(self.start("strip-listed", SCENE), (400, {"error": "listed-only"}))  # valid shape
        for counter, light in enumerate(([], {}, 1), 1):
            with self.subTest(light=light):
                self.assertEqual(self.post("/api/start", light=light, expect_playback=STOPPED), BAD)
                self.assertEqual(self.api.handle(request("/api/start", dict(
                    contract_version=3, light=light, expect_playback=STOPPED), counter=counter,
                    client="0000000000000f10")), BAD)

    def test_fake_timer_look_never_blocks_a_reply_and_keeps_its_colour(self):
        self.ok("/api/settings", light="strip", duration=1)
        self.ok("/api/start", light="strip")
        adapter = self.runtime.registry.get("strip").adapter
        prefs = self.api._playback("strip", self.runtime.clock())
        chosen = prefs["favourites"][int(prefs["chosen"]) - 1]["colour"]
        other = next(str(i) for i in range(1, 7) if str(i) != prefs["chosen"]
                     and prefs["favourites"][i - 1]["colour"] != chosen)
        owner = self.runtime.registry.get("strip").config.adapter.credential_owner
        permit, sent = self.api.controller_permits[owner], []
        original = adapter.set_power

        def set_power(on, **kwargs):
            sent.append(kwargs.get("colour"))
            return original(on, **kwargs)

        with patch.object(adapter, "set_power", set_power):
            permit.acquire()  # the strip's controller is busy when its timer ends
            try:
                started = time.monotonic()
                ticker = threading.Thread(target=lambda: self.runtime.advance(60), daemon=True)
                ticker.start()
                ticker.join(5)
                self.assertFalse(ticker.is_alive(), "the fake blocked on a busy controller")
                self.assertEqual(self.post("/api/start", light="pendant")[0], 200)
                self.assertLess(time.monotonic() - started, 2)  # nobody waited for the busy owner
                self.assertEqual(sent, [])
                self.assertEqual(len(self.runtime.timer_looks), 1)  # kept for a later tick
                self.assertEqual(self.post("/api/chosen", light="strip", chosen=other)[0], 200)
            finally:
                permit.release()
            self.runtime.advance(1)
        self.assertEqual(sent, [chosen])  # captured at expiry, not recoloured
        self.assertEqual(self.runtime.timer_looks, [])

    # gate g1028i round 3
    def test_another_lights_timer_is_not_settled_during_a_mapped_send(self):
        self.mapped_strip(duration=1)
        self.ok("/api/start", light="strip")
        self.runtime.advance(59)  # the strip's old timer ends in one second
        adapter, pendant = self.runtime.registry.get("strip").adapter, []
        original = adapter.play_effect

        def play_effect(*args, **kwargs):
            if not pendant:  # the strip's renewal is in flight past its old end
                self.runtime.clock.advance(1.25)
                pendant.append(self.post("/api/start", light="pendant", expect_playback=STOPPED,
                                         client="fedcba9876543210"))
            return original(*args, **kwargs)

        with patch.object(adapter, "play_effect", play_effect):
            self.assertEqual(self.post("/api/start", light="strip")[0], 200)
        self.assertEqual(pendant[0][0], 200)
        p = self.api.playbacks["strip"]
        self.assertTrue(p["running"])
        self.assertIsNotNone(p["now"]["sent"])

    def test_final_step_settles_only_the_addressed_light(self):
        self.ok("/api/settings", light="pendant", duration=1)
        self.ok("/api/start", light="pendant")
        self.runtime.advance(59)
        self.runtime.clock.advance(1.5)  # the pendant's timer is due, not yet ended
        pendant = self.runtime.registry.get("pendant").adapter
        with patch.object(pendant, "set_power", side_effect=AssertionError("other light dispatched")), \
                patch.object(pendant, "cancel", side_effect=AssertionError("other light cancelled")):
            self.assertEqual(self.start("strip", STOPPED)[0], 200)
        self.assertTrue(self.api.playbacks["pendant"]["running"])  # left to its own timer path
        self.assertEqual(self.runtime.timer_looks, [])

    def queued_behind_busy_controller(self, light, *requests):
        """Queue `requests` (client, value) in order behind a busy controller,
        then release it; returns each client's reply."""
        owner = self.runtime.registry.get(light).config.adapter.credential_owner
        permit, results, threads = self.api.controller_permits[owner], {}, []

        def client(name, value):
            results[name] = self.api.handle(request("/api/start", dict(contract_version=3, light=light, **value),
                                                     counter=1, client=name))

        permit.acquire()  # the controller is busy
        try:
            for name, value in requests:
                count = self.api.waiter_sequence + 1
                threads.append(threading.Thread(target=client, args=(name, value), daemon=True))
                threads[-1].start()
                deadline = time.monotonic() + 2
                while self.api.waiter_sequence < count and time.monotonic() < deadline:
                    time.sleep(.005)
                self.assertGreaterEqual(self.api.waiter_sequence, count)
        finally:
            permit.release()
        for thread in threads:
            thread.join(10)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        return results

    def test_a_conditional_waiter_neither_supersedes_nor_is_superseded(self):
        older, newer = "00000000000000a1", "00000000000000b2"
        refused = (503, {"error": "deadline-exceeded"})
        # Existing rule, for reference: a newer unconditional Start supersedes.
        results = self.queued_behind_busy_controller("strip", (older, {}), (newer, {}))
        self.assertEqual((results[older], results[newer][0]), (refused, 200))
        # Either may acquire the controller first; each keeps its own outcome:
        # the unconditional one succeeds, the conditional one succeeds if it
        # runs first and is otherwise stale (it never coalesces either way).
        for order in ("older-unconditional", "older-conditional"):
            with self.subTest(order=order):
                self.control(dict(action="reset"))
                self.api = self.runtime.api
                plain, conditional = (older, newer) if order == "older-unconditional" else (newer, older)
                requests = sorted(((plain, {}), (conditional, dict(expect_playback=STOPPED))))
                results = self.queued_behind_busy_controller("strip", *requests)
                self.assertEqual(results[plain][0], 200)
                self.assertTrue(results[conditional][0] == 200 or results[conditional] == STALE, results)
                self.assertTrue(self.api.playbacks["strip"]["running"])

    def test_equal_conditional_starts_each_keep_their_own_outcome(self):
        self.mapped_strip()
        self.ok("/api/start", light="strip")
        since = self.runtime.clock().mono
        self.assertEqual(self.writes("strip", since), ["effect"])  # that Start's own effect
        results = self.queued_behind_busy_controller(
            "strip", ("00000000000000a1", dict(expect_playback=SCENE)), ("00000000000000b2", dict(expect_playback=SCENE)))
        self.assertEqual([code for code, _ in results.values()], [200, 200])
        self.assertEqual(self.writes("strip", since), ["effect"] * 3)  # each sent its own

    def test_conditional_envelope_and_other_routes_refuse_before_listed_only_or_revision(self):
        self.assertEqual(self.post("/api/start", light="strip-listed", expect_playback=STOPPED, extra=1), BAD)
        self.assertEqual(self.post("/api/start", light="strip-listed", expect_playback=STOPPED), (400, {"error": "listed-only"}))
        for path, value in (("/api/house/start", dict(program="rainbow", expect=99)),
                            ("/api/stop", dict(light="strip-listed", look="off")),
                            ("/api/settings", dict(light="strip-listed", brightness=40)),
                            ("/api/effects/play", dict(light="strip-listed", effect="wled:0")),
                            ("/api/favourites", dict(light="strip-listed", favourites=[])),
                            ("/api/scenes/hide", dict(id="sea", expect=99))):
            with self.subTest(path=path):
                self.assertEqual(self.post(path, expect_playback=STOPPED, **value), BAD)
        self.assertEqual(self.api._view()["library_revision"], 0)

    def test_fake_drain_is_pinned_to_its_fixture(self):
        self.ok("/api/settings", light="strip", duration=1)
        self.ok("/api/start", light="strip")
        self.runtime.advance(59)
        self.runtime.clock.advance(1.5)  # due; the tick below ends it
        old_api = self.api
        paused, resume, original, errors = threading.Event(), threading.Event(), old_api.preflight, []

        def preflight(light, **kwargs):
            if kwargs.get("stop"):
                paused.set()
                if not resume.wait(5):
                    raise AssertionError("never resumed")
            return original(light, **kwargs)

        def tick():
            try:
                self.runtime.timers()
            except BaseException as error:  # asserted on the test thread
                errors.append(error)

        with patch.object(old_api, "preflight", preflight):
            ticker = threading.Thread(target=tick, daemon=True)
            ticker.start()
            self.assertTrue(paused.wait(5))  # the old look is mid-drain
            self.control(dict(action="reset"))
            self.api, self.counters = self.runtime.api, {}
            while self.api.generations["strip"] < old_api.generations["strip"]:
                self.ok("/api/start", light="strip")
            self.assertTrue(self.api.playbacks["strip"]["running"])
            before = [e for e in self.runtime.capture()["events"] if e["light"] == "strip" and e["operation"] != "read"]
            resume.set()
            ticker.join(10)
        self.assertFalse(ticker.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(self.api.playbacks["strip"]["running"])
        after = [e for e in self.runtime.capture()["events"] if e["light"] == "strip" and e["operation"] != "read"]
        self.assertEqual(after, before)  # nothing reached the replaced fixture's strip

    def test_a_request_outliving_a_reset_settles_nothing(self):
        self.runtime.advance(120)  # the old fixture's clock will be past the new run's end
        old_api, old_clock, started = self.api, self.runtime.clock, []

        def reset_and_start():
            self.control(dict(action="reset"))
            self.api, self.counters = self.runtime.api, {}
            self.ok("/api/settings", light="strip", duration=1)
            self.ok("/api/start", light="strip")
            self.assertLess(self.api.playbacks["strip"]["ends_at"], old_clock().wall)
            self.runtime.clock.advance(61)  # the new run is due too, awaiting its own tick
            started.append(self.snapshot())

        with self.between(reset_and_start):
            reply = old_api.handle(request("/api/start", dict(contract_version=3, light="strip",
                                                              expect_playback=STOPPED), counter=1, client="00000000000000f6"))
        self.assertEqual(reply[0], 200)  # within the old fixture
        self.assertIsNot(self.runtime.api, old_api)
        self.assertEqual(self.snapshot(), started[0])  # the new run, timer and queue untouched
        self.assertTrue(self.api.playbacks["strip"]["running"])  # due, left to the new fixture's tick
        self.assertEqual(self.runtime.timer_looks, [])
        self.assertEqual([op for op in self.writes("strip", 0) if op != "effect"], [])

    def test_a_drain_during_reset_uses_one_fixture(self):
        self.ok("/api/settings", light="strip", duration=1)
        self.ok("/api/start", light="strip")
        self.runtime.advance(59)
        self.runtime.clock.advance(1.5)
        old = self.runtime.fixture
        with old.api.lock:  # the old look is queued, not yet dispatched
            self.runtime.settle_ends(old, old.api.clock())
        self.assertEqual(len(old.looks), 1)
        paused, resume, errors, original = threading.Event(), threading.Event(), [], fake.APIv3

        def api(*args, **kwargs):  # reset has published its new registry, not yet its API
            paused.set()
            if not resume.wait(5):
                raise AssertionError("never resumed")
            return original(*args, **kwargs)

        def reset():
            try:
                self.runtime.reset()
            except BaseException as error:
                errors.append(error)

        with patch.object(fake, "APIv3", api):
            thread = threading.Thread(target=reset, daemon=True)
            thread.start()
            self.assertTrue(paused.wait(5))
            self.assertIsNot(self.runtime.registry, old.registry)
            new_strip = self.runtime.registry.get("strip").adapter
            self.runtime.timer_look_dispatch()  # one fixture: the old API, registry and queue
            resume.set()
            thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual([e.operation for e in new_strip.events if e.operation != "read"], [])
        self.assertEqual([e.operation for e in old.registry.get("strip").adapter.events
                          if e.operation != "read"], ["colour"])
        self.assertEqual(old.looks, [])

    def test_concurrent_drains_never_lose_a_timer_look(self):
        owner = self.runtime.registry.get("strip").config.adapter.credential_owner
        a_took, a_go, b_in, b_go, threads = (threading.Event(), threading.Event(), threading.Event(),
                                             threading.Event(), {})

        class Busy:  # the strip's controller is busy; drain A pauses after taking its batch
            def acquire(self, blocking=True):
                if threading.current_thread() is threads.get("a"):
                    a_took.set()
                    a_go.wait(5)
                return False

        class Looks(list):  # drain B pauses between copying and clearing the queue
            def __delitem__(self, key):
                if threading.current_thread() is threads.get("b"):
                    b_in.set()
                    b_go.wait(5)
                super().__delitem__(key)

        self.ok("/api/settings", light="strip", duration=1)
        self.ok("/api/start", light="strip")
        self.runtime.advance(59)
        self.runtime.fixture.looks = self.runtime.timer_looks = looks = Looks()
        errors = []

        def drain():
            try:
                self.runtime.timer_look_dispatch()
            except BaseException as error:  # asserted on the test thread
                errors.append(error)

        with patch.dict(self.api.controller_permits, {owner: Busy()}):
            self.runtime.clock.advance(1.5)
            self.runtime.timers()
            self.assertEqual(len(looks), 1)  # kept for a later tick
            threads["a"] = threading.Thread(target=drain, daemon=True)
            threads["b"] = threading.Thread(target=drain, daemon=True)
            threads["a"].start()
            self.assertTrue(a_took.wait(5))
            threads["b"].start()
            self.assertTrue(b_in.wait(5))
            a_go.set()  # A reinserts its kept look while B is mid-removal
            threads["a"].join(.3)
            b_go.set()
            for thread in threads.values():
                thread.join(5)
            self.assertFalse(any(thread.is_alive() for thread in threads.values()))
        self.assertEqual(errors, [])
        self.assertEqual(len(looks), 1)
        self.runtime.timer_look_dispatch()
        self.assertEqual(self.writes("strip", 0), ["colour"])

    def test_a_reply_never_dispatches_a_timer_look(self):
        self.ok("/api/settings", light="strip", duration=1)
        self.ok("/api/start", light="strip")
        self.runtime.advance(59)
        self.runtime.clock.advance(1.5)  # due; no tick has run
        adapter, sent = self.runtime.registry.get("strip").adapter, []
        original = adapter.set_power
        with patch.object(adapter, "set_power", lambda *a, **k: sent.append(True) or original(*a, **k)):
            started = time.monotonic()
            self.assertEqual(self.start("strip", SCENE), STALE)  # its final step ended the timer
            self.assertLess(time.monotonic() - started, 2)
            self.assertEqual((sent, len(self.runtime.timer_looks)), ([], 1))  # left for the tick
            # Even with the reply's budget spent, nothing is sent on a reply.
            self.control(dict(action="fault", light="pendant", kind="deadline-exceeded"))
            self.assertEqual(self.start("pendant"), (503, {"error": "deadline-exceeded"}))
            self.assertEqual((sent, len(self.runtime.timer_looks)), ([], 1))
        self.runtime.timers()  # the next tick
        self.assertEqual(self.runtime.timer_looks, [])
        self.assertEqual(self.writes("strip", 0), ["colour"])

    def test_f2_a_rejected_conditional_waiter_supersedes_no_older_waiter(self):
        owner = self.runtime.registry.get("strip").config.adapter.credential_owner
        permit, results = self.api.controller_permits[owner], {}

        def client(name, value):
            results[name] = self.api.handle(request("/api/start", dict(contract_version=3, light="strip", **value),
                                                     counter=1, client=name))

        def queued(count):
            deadline = time.monotonic() + 2
            while self.api.waiter_sequence < count and time.monotonic() < deadline:
                time.sleep(.005)
            self.assertGreaterEqual(self.api.waiter_sequence, count)

        permit.acquire()  # the controller is busy
        base = self.api.waiter_sequence
        try:
            older = threading.Thread(target=client, args=("00000000000000a1", {}), daemon=True)
            older.start()
            queued(base + 1)
            newer = threading.Thread(target=client, args=("00000000000000b2", dict(expect_playback=STOPPED)), daemon=True)
            newer.start()
            queued(base + 2)
            self.ok("/api/settings", light="strip", program="sea")  # the conditional one is now stale
        finally:
            permit.release()
        for thread in (older, newer):
            thread.join(10)
        self.assertEqual(results["00000000000000b2"], STALE)
        self.assertEqual(results["00000000000000a1"][0], 200)
        self.assertTrue(self.api.playbacks["strip"]["running"])

    def test_f3_pending_look_is_dropped_only_after_the_expectation_matches(self):
        adapter, calls = self.runtime.registry.get("strip").adapter, []

        def check_start(*, drop_look=True):
            calls.append("check+drop" if drop_look else "check")

        with patch.object(adapter, "check_start", check_start, create=True), \
                patch.object(adapter, "drop_start_look", lambda: calls.append("drop"), create=True):
            self.assertEqual(self.start("strip", SCENE), STALE)
            self.assertEqual(calls, [])  # the first compare precedes preflight
            with self.between(lambda: self.ok("/api/settings", light="strip", program="sea")):
                self.assertEqual(self.start("strip", STOPPED), STALE)
            # Both conditional checks are read-only; a final mismatch drops nothing.
            self.assertEqual(calls, ["check", "check"])
            calls.clear()
            self.assertEqual(self.start("strip", expect(False, None, "sea"))[0], 200)
            self.assertEqual(calls, ["check", "check", "drop"])

    def test_f6_expired_conditional_start_still_reports_an_observable_mismatch(self):
        self.control(dict(action="fault", light="strip", kind="deadline-exceeded"))
        self.assertEqual(self.start("strip"), (503, {"error": "deadline-exceeded"}))
        self.assertEqual(self.start("strip", SCENE), STALE)
        self.assertEqual(self.start("strip", STOPPED), (503, {"error": "deadline-exceeded"}))
        self.assertFalse(self.api.playbacks["strip"]["running"])

    def test_f6_never_commits_after_the_deadline_passes_during_the_final_step(self):
        original = self.api.acceptance

        @contextmanager
        def slow(light):
            self.runtime.clock.advance(3.1)
            with original(light) as at:
                yield at

        self.api.acceptance = slow
        self.assertEqual(self.start("strip", STOPPED), (503, {"error": "deadline-exceeded"}))
        self.assertFalse(self.api.playbacks["strip"]["running"])

    def test_f7_a_newly_hidden_selection_does_not_mask_a_mismatch(self):
        programs = [p["id"] for p in self.api._view()["programs"]]
        last = programs[-1]
        for sid in programs[:-1]:
            self.ok("/api/scenes/hide", id=sid)
        self.ok("/api/settings", light="strip", program=last)
        self.ok("/api/start", light="strip")
        with self.between(lambda: self.ok("/api/scenes/hide", id=last, client="fedcba9876543210")):
            self.assertEqual(self.start("strip", expect(True, "scene", last)), STALE)
        p = self.api.playbacks["strip"]
        self.assertEqual((p["running"], p["settings"]["program"]), (False, last))  # retained, hidden
        self.assertEqual(self.start("strip", expect(False, None, last)), BAD)  # equal: still 400

    def test_f8_conditional_start_uses_the_acceptance_moment(self):
        self.ok("/api/settings", light="strip", duration=1)
        original, fired = self.api.preflight, []

        def preflight(light, **kwargs):
            if kwargs.get("scene") and not fired:
                fired.append(True)
                self.runtime.clock.advance(2)
            return original(light, **kwargs)

        entered = self.runtime.clock()
        with patch.object(self.api, "preflight", preflight):
            code, status = self.start("strip", STOPPED)
        self.assertEqual(code, 200)
        accepted = self.runtime.clock()
        self.assertEqual(accepted.wall, entered.wall + 2)
        p = self.api.playbacks["strip"]
        self.assertEqual((p["started_at"], p["ends_at"]), (accepted.wall, accepted.wall + 60))
        self.assertEqual(self.api.intents["strip"]["at"], accepted.mono)
        self.assertEqual(status["server_time"], accepted.wall)
        row = next(l for l in status["lights"] if l["id"] == "strip")["playback"]
        self.assertEqual(row["started_at"], accepted.wall)

    def test_f9_fake_timer_look_holds_the_controller_permit_through_dispatch(self):
        self.mapped_strip(duration=1)
        self.ok("/api/start", light="strip")
        adapter = self.runtime.registry.get("strip").adapter
        entered, release, original = threading.Event(), threading.Event(), adapter.set_power

        def set_power(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            return original(*args, **kwargs)

        results = {}
        with patch.object(adapter, "set_power", set_power):
            ticker = threading.Thread(target=lambda: self.runtime.advance(60), daemon=True)
            ticker.start()
            self.assertTrue(entered.wait(5))
            starter = threading.Thread(target=lambda: results.setdefault("start", self.runtime.handle(request(
                "/api/start", dict(contract_version=3, light="strip"), counter=1, client="fedcba9876543210"))),
                daemon=True)
            starter.start()
            time.sleep(.2)  # the Start must wait for the permit the look holds
            self.assertNotIn("start", results)
            release.set()
            ticker.join(10)
            starter.join(10)
        self.assertEqual(results["start"][0], 200)
        p, frame = self.api.playbacks["strip"], adapter.read_frame()["frame"]
        self.assertTrue(p["running"])
        self.assertIsNotNone(frame)
        self.assertEqual(frame["sent"], p["now"]["sent"])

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

    def during_preparation(self, runtime, action, *, call=1):
        """Run `action` inside the call-th Start preflight (2: after admission)."""
        original, calls = runtime.api.preflight, []

        def preflight(light, **kwargs):
            if kwargs.get("scene"):
                calls.append(True)
                if len(calls) == call:
                    action()
            return original(light, **kwargs)
        return patch.object(runtime.api, "preflight", preflight)

    def test_f4_profiled_pendant_detection_waiting_for_the_lock_is_merged(self):
        runtime, adapter, mqtt = self.pendant_runtime(recovery_profile=True)
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        client = mqtt.clients[-1]
        for _ in range(3):
            self.clock.advance(1)
            runtime.paint("pendant")
        self.assertTrue(adapter._owned)
        self.clock.advance(1.5)  # outside the own-output window
        paho = []

        def arrives():
            # Delivered on its own thread, which then waits for api.lock.
            thread = threading.Thread(target=lambda: self.command(adapter, client, dict(state="OFF")), daemon=True)
            thread.start()
            paho.append(thread)
            deadline = time.monotonic() + 2
            while not getattr(runtime, "profiled_foreign", None) and time.monotonic() < deadline:
                time.sleep(.005)

        with self.during_preparation(runtime, arrives, call=2):
            reply = self.bounded(lambda: self.post(runtime, "/api/start", expect_playback=SCENE))
        paho[0].join(5)
        self.assertFalse(paho[0].is_alive())
        self.assertEqual(reply, STALE)
        ended = runtime.api.playbacks["pendant"]["last_end"]
        self.assertFalse(runtime.api.playbacks["pendant"]["running"])
        self.assertEqual((ended["reason"], ended["look"]), ("foreign", "none"))
        self.assertFalse(runtime.profiled_foreign)

    def profiled_idle(self):
        runtime, adapter, mqtt = self.pendant_runtime(recovery_profile=True)
        self.assertFalse(runtime.api.playbacks["pendant"]["running"])
        self.assertNotIn("pendant", runtime.owned_generations)
        return runtime, adapter, None

    def foreign_during_second_preflight(self, runtime, adapter, client, **start):
        paho = []

        def detection():
            # The adapter's own notification pair for one detection, on the
            # Paho thread: the summary, then the generic foreign callback.
            from service.adapters.pendant import ForeignSummary
            runtime.pendant_foreign_summary(ForeignSummary("up", "OFF", False, self.clock().mono))
            runtime.foreign("pendant")

        def arrives():
            thread = threading.Thread(target=detection, daemon=True)
            thread.start()
            paho.append(thread)
            deadline = time.monotonic() + .5
            while not getattr(runtime, "profiled_foreign", None) and time.monotonic() < deadline:
                time.sleep(.005)

        with self.during_preparation(runtime, arrives, call=2):
            reply = self.bounded(lambda: self.post(runtime, "/api/start", **start))
        paho[0].join(5)
        self.assertFalse(paho[0].is_alive())
        runtime.process_events()
        return reply

    def test_profiled_detection_merged_by_the_final_step_cannot_end_the_accepted_start(self):
        runtime, adapter, client = self.profiled_idle()
        reply = self.foreign_during_second_preflight(runtime, adapter, client, expect_playback=STOPPED)
        self.assertEqual(reply[0], 200)
        # Both notifications of that one detection precede this Start.
        self.assertTrue(runtime.api.playbacks["pendant"]["running"])
        self.assertIsNone(runtime.api.playbacks["pendant"]["last_end"])

    def test_profiled_detection_without_the_key_keeps_its_existing_effect(self):
        # Unchanged absent-key behaviour (as on 7a6448d): the callback waits for
        # the lock, then ends the Start that committed meanwhile as foreign.
        runtime, adapter, client = self.profiled_idle()
        reply = self.foreign_during_second_preflight(runtime, adapter, client)
        self.assertEqual(reply[0], 200)
        self.assertFalse(runtime.api.playbacks["pendant"]["running"])
        self.assertEqual(runtime.api.playbacks["pendant"]["last_end"]["reason"], "foreign")

    def paused_detection(self, runtime, profile):
        """Deliver one pendant detection on its own thread: summary, then a
        pause, then its generic notification (the adapter's _foreign order)."""
        from service.adapters.pendant import ForeignSummary
        delivered, resume = threading.Event(), threading.Event()

        def detection():
            runtime.pendant_foreign_summary(ForeignSummary("up", "OFF", False, self.clock().mono))
            delivered.set()
            resume.wait(5)
            runtime.foreign("pendant")

        thread = threading.Thread(target=detection, daemon=True)
        thread.start()
        self.assertTrue(delivered.wait(5))
        return thread, resume

    def test_a_detection_processed_before_the_step_acts_as_for_an_unconditional_start(self):
        # The summary is processed before the Start (not merged by its final
        # step); its later generic notification uses the existing path, exactly
        # as after an unconditional Start (absent-key behaviour, as on 7a6448d).
        for profile in (True, False):
            outcomes = []
            for conditional in (False, True):
                with self.subTest(profile=profile, conditional=conditional):
                    runtime, adapter, mqtt = self.pendant_runtime(recovery_profile=profile)
                    try:
                        self.assertFalse(runtime.api.playbacks["pendant"]["running"])
                        thread, resume = self.paused_detection(runtime, profile)
                        start = dict(expect_playback=STOPPED) if conditional else {}
                        try:
                            self.assertEqual(self.post(runtime, "/api/start", **start)[0], 200)
                        finally:
                            resume.set()
                            thread.join(5)
                        self.assertFalse(thread.is_alive())
                        runtime.process_events()
                        p = runtime.api.playbacks["pendant"]
                        outcomes.append((p["running"], (p["last_end"] or {}).get("reason")))
                    finally:
                        runtime.close()
            self.assertEqual(outcomes, [(False, "foreign")] * 2)

    def test_final_step_merges_only_its_lights_queued_events(self):
        runtime, adapter, client = self.playing()
        generation = runtime.api.generations["pendant"]
        runtime.events.put(("other", 3))  # another light: never settled here
        runtime.foreign("pendant")
        runtime.events.put(("other", 7))
        with runtime.api.lock, runtime.acceptance("pendant") as at:
            self.assertEqual(at, self.clock())
            self.assertFalse(runtime.api.playbacks["pendant"]["running"])  # its queued end, merged
            self.assertEqual(list(runtime.pending_events), [("other", 3), ("other", 7)])
            runtime.foreign("pendant")  # a later arrival: the existing path and fence, not held
            self.assertEqual(runtime.events.get_nowait(), ("pendant", runtime.api.generations["pendant"]))
        self.assertEqual(runtime.api.generations["pendant"], generation + 1)
        self.assertTrue(runtime.events.empty())

    def test_a_failing_merge_keeps_every_unprocessed_event(self):
        runtime, adapter, client = self.playing()
        generation = runtime.api.generations["pendant"]
        for event in (("pendant", generation - 1), ("other", 3), ("pendant", generation)):
            runtime.events.put(event)
        original, calls = runtime._process_event, []

        def process(event):
            calls.append(event)
            if len(calls) == 1:
                raise RuntimeError("local cancellation failed")
            return original(event)

        with patch.object(runtime, "_process_event", process), runtime.api.lock:
            with self.assertRaises(RuntimeError):
                with runtime.acceptance("pendant"):
                    self.fail("never accepted")
        self.assertEqual(calls, [("pendant", generation - 1)])  # taken, then it failed
        self.assertEqual(list(runtime.pending_events), [("pendant", generation), ("other", 3)])
        self.assertTrue(runtime.api.playbacks["pendant"]["running"])
        runtime._process_event(runtime.pending_events.popleft())  # the ordinary drain still ends the run
        self.assertFalse(runtime.api.playbacks["pendant"]["running"])

    def late_end_outcome(self, source, conditional):
        """Deliver one foreign end right after the Start becomes current."""
        if source == "profiled":
            if getattr(self, "active_runtime", None) is not None:
                self.active_runtime.close()
            runtime, adapter, mqtt = self.pendant_runtime(recovery_profile=True)
            self.active_runtime = runtime
            self.assertEqual(self.post(runtime, "/api/start")[0], 200)
            for _ in range(3):
                self.clock.advance(1)
                runtime.paint("pendant")
            self.clock.advance(1.5)  # outside the own-output window
        else:
            runtime, adapter, client = self.playing()
            self.clock.advance(1.5)
        paho, original = [], runtime.api.begin

        def deliver():
            if source == "generic":
                runtime.foreign("pendant")
                return
            from service.adapters.pendant import ForeignSummary

            def detection():
                runtime.pendant_foreign_summary(ForeignSummary("up", "OFF", False, self.clock().mono))
                runtime.foreign("pendant")
            paho.append(threading.Thread(target=detection, daemon=True))
            paho[-1].start()
            deadline = time.monotonic() + 2
            while not runtime.profiled_foreign and time.monotonic() < deadline:
                time.sleep(.005)

        def begin(*args, **kwargs):
            result = original(*args, **kwargs)
            deliver()  # the Start is the light's current operation now
            return result

        start = dict(expect_playback=SCENE) if conditional else {}
        before = deepcopy(runtime.api.playbacks["pendant"]["last_end"])
        with patch.object(runtime.api, "begin", begin):
            reply = self.bounded(lambda: self.post(runtime, "/api/start", **start))
        for thread in paho:
            thread.join(5)
            self.assertFalse(thread.is_alive())
        runtime.process_events()
        p = runtime.api.playbacks["pendant"]
        ended = p["last_end"]["reason"] if p["last_end"] != before else None
        return reply[0], reply[1]["running"], p["running"], ended

    def test_an_end_after_acceptance_acts_as_after_an_unconditional_start(self):
        for source in ("generic", "profiled"):
            with self.subTest(source=source):
                outcomes = [self.late_end_outcome(source, conditional) for conditional in (False, True)]
                self.assertEqual(outcomes[1], outcomes[0])
                self.assertEqual(outcomes[0][:2], (200, True))

    def test_one_off_after_acceptance_acts_as_after_an_unconditional_start(self):
        # The reviewer's sequence: one OFF after acceptance, its generic
        # notification paused, an unconditional Start, then the notification.
        # Whatever the existing path does, A13 adds nothing to it.
        for profile in (True, False):
            outcomes = []
            for conditional in (False, True):
                with self.subTest(profile=profile, conditional=conditional):
                    runtime, adapter, mqtt = self.pendant_runtime(recovery_profile=profile)
                    try:
                        start = dict(expect_playback=STOPPED) if conditional else {}
                        self.assertEqual(self.post(runtime, "/api/start", **start)[0], 200)
                        self.clock.advance(1.5)  # outside the own-output window
                        thread, resume = self.paused_detection(runtime, profile)
                        try:
                            runtime.process_events()
                            first = runtime.api.playbacks["pendant"]["last_end"]
                            self.assertEqual(self.post(runtime, "/api/start")[0], 200)
                        finally:
                            resume.set()
                            thread.join(5)
                        self.assertFalse(thread.is_alive())
                        runtime.process_events()
                        p = runtime.api.playbacks["pendant"]
                        outcomes.append(((first or {}).get("reason"), p["running"],
                                         (p["last_end"] or {}).get("reason")))
                    finally:
                        runtime.close()
            self.assertEqual(outcomes[1], outcomes[0])

    def test_a_refused_conditional_start_binds_no_detection(self):
        # The reviewer's case: the OFF summary is processed while idle, its
        # generic notification is paused, a conditional Start is refused at its
        # final step, then an unconditional Start runs ("before"). Also the
        # refusal of a conditional restart of that run ("after"). Either way,
        # exactly as without the refused Start.
        for profile in (True, False):
            for order in ("before", "after"):
                outcomes = []
                for conditional in (False, True):
                    with self.subTest(profile=profile, order=order, conditional=conditional):
                        outcomes.append(self.refused_with_paused_detection(profile, order, conditional))
                self.assertEqual(outcomes[1], outcomes[0])
                self.assertEqual(outcomes[0], (False, "foreign"))  # the existing absent-key effect

    def queued_detection(self, runtime):
        """Start one detection on its own thread and return once its summary
        is queued; its generic notification waits for `resume`."""
        from service.adapters.pendant import ForeignSummary
        resume = threading.Event()

        def detection():
            runtime.pendant_foreign_summary(ForeignSummary("up", "OFF", False, self.clock().mono))
            resume.wait(5)
            runtime.foreign("pendant")

        thread = threading.Thread(target=detection, daemon=True)
        thread.start()
        deadline = time.monotonic() + 2
        while not runtime.profiled_foreign and runtime.events.empty() and time.monotonic() < deadline:
            time.sleep(.005)
        return thread, resume

    def test_a_refused_start_that_merged_a_detection_binds_nothing(self):
        # The final step merges the summary, then refuses: the generic
        # notification keeps its existing effect on the next (unconditional) run.
        for profile in (True, False):
            outcomes = []
            for conditional in (False, True):
                with self.subTest(profile=profile, conditional=conditional):
                    runtime, adapter, mqtt = self.pendant_runtime(recovery_profile=profile)
                    held = []
                    try:
                        if conditional:
                            original, compared = runtime.api._compare_playback, []

                            def compare(light, expect):
                                if expect is not None:
                                    compared.append(expect)
                                    if len(compared) == 2:  # merged, then different at the final step
                                        raise AdapterError("stale")
                                return original(light, expect)

                            with self.during_preparation(runtime, lambda: held.append(self.queued_detection(runtime)),
                                                         call=2), patch.object(runtime.api, "_compare_playback", compare):
                                reply = self.bounded(lambda: self.post(runtime, "/api/start", expect_playback=STOPPED))
                            self.assertEqual(reply, STALE)
                            self.assertFalse(runtime.profiled_foreign)  # merged by that final step
                            self.assertTrue(runtime.events.empty())
                        else:
                            held.append(self.queued_detection(runtime))
                        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
                    finally:
                        for thread, resume in held:
                            resume.set()
                            thread.join(5)
                    self.assertFalse(any(thread.is_alive() for thread, _ in held))
                    runtime.process_events()
                    p = runtime.api.playbacks["pendant"]
                    outcomes.append((p["running"], (p["last_end"] or {}).get("reason")))
                    runtime.close()
            self.assertEqual(outcomes[1], outcomes[0])
            self.assertEqual(outcomes[0], (False, "foreign"))  # the existing absent-key effect

    def refused_with_paused_detection(self, profile, order, conditional):
        runtime, adapter, mqtt = self.pendant_runtime(recovery_profile=profile)
        thread, resume = self.paused_detection(runtime, profile)
        try:
            runtime.process_events()  # the summary, processed while idle
            self.assertFalse(runtime.api.playbacks["pendant"]["running"])
            if order == "after":
                self.assertEqual(self.post(runtime, "/api/start")[0], 200)
            if conditional:
                original, compared = runtime.api._compare_playback, []

                def compare(light, expect):
                    if expect is not None:
                        compared.append(expect)
                        if len(compared) == 2:  # equal first, different at the final step
                            raise AdapterError("stale")
                    return original(light, expect)

                with patch.object(runtime.api, "_compare_playback", compare):
                    playback = SCENE if order == "after" else STOPPED
                    self.assertEqual(self.post(runtime, "/api/start", expect_playback=playback), STALE)
                self.assertEqual(len(compared), 2)
            if order == "before":
                self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        finally:
            resume.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        runtime.process_events()
        p = runtime.api.playbacks["pendant"]
        outcome = (p["running"], (p["last_end"] or {}).get("reason"))
        runtime.close()
        return outcome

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


class WireA13(unittest.TestCase):
    """Through the fake's HTTP handler, as a reader would."""

    @classmethod
    def setUpClass(cls):
        cls.server = fake.Server()
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(3)

    def setUp(self):
        self.server.runtime.reset()

    def call(self, value, counter, *, path="/api/start"):
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        try:
            conn.request("POST", path, body=json.dumps(value).encode(), headers={
                "X-Farbspiel": "1", "Content-Type": "application/json", "X-Farbspiel-Op": f"0123456789abcdef.{counter}"})
            reply = conn.getresponse()
            return reply.status, json.loads(reply.read())
        finally:
            conn.close()

    def test_absent_key_malformed_light_then_reused_counter_matches_7a6448d(self):
        self.assertEqual(self.call(dict(contract_version=3, light=[]), 1), (500, {"error": "internal"}))
        self.assertEqual(self.call(dict(contract_version=3, light="strip"), 1)[0], 200)

    def test_key_on_another_route_with_a_malformed_light_is_bad_request_and_consumes_its_counter(self):
        for counter, (path, value) in enumerate((("/api/stop", dict(look="off")),
                                                 ("/api/effects/play", dict(effect="wled:0"))), 1):
            with self.subTest(path=path):
                self.assertEqual(self.call(dict(contract_version=3, light=[], expect_playback=STOPPED, **value),
                                           counter, path=path), BAD)
                self.assertEqual(self.call(dict(contract_version=3, light="strip", **value), counter, path=path), STALE)

    def test_conditional_malformed_light_is_bad_request_and_consumes_its_counter(self):
        self.assertEqual(self.call(dict(contract_version=3, light=[], expect_playback=STOPPED), 1), BAD)
        self.assertEqual(self.call(dict(contract_version=3, light="strip"), 1), STALE)


class HueA13(unittest.TestCase):
    """The Hue stream seam: look cancellation and deferred DTLS close."""

    def seam(self):
        adapter, model, bridge, stream, codec = hue_stream.make_stream_seam(self)
        context = lambda: DispatchContext(model.clock().mono + 3, lambda: True)
        self.assertIsNone(adapter.apply_colours(hue_stream.frame_for(adapter), start=True, context=context()).error)
        return adapter, stream, codec, context

    def test_f3_read_only_start_check_keeps_a_pending_look_until_dropped(self):
        adapter, stream, codec, context = self.seam()
        self.assertIsNone(adapter.set_power(False, stop=True, context=context()).error)
        self.assertIn(hue_stream.AREA, stream._looks)
        self.assertTrue(stream.releasing(adapter.binding))
        with self.assertRaises(AdapterError):
            adapter.check_start(drop_look=False)
        self.assertIn(hue_stream.AREA, stream._looks)  # a stale conditional Start keeps the off look
        adapter.drop_start_look()
        self.assertNotIn(hue_stream.AREA, stream._looks)

if __name__ == "__main__":
    unittest.main()
