"""A13 conditional light Start: the v3 fake (APIv3) and the real runtime.

Loopback-only, synthetic devices, deterministic clocks. Interleavings are
injected at the controller-permit wait, which runs between the first compare
and the final step without the state lock held.
"""

from contextlib import contextmanager, ExitStack
from copy import deepcopy
from functools import wraps
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import threading
import unittest
from unittest.mock import patch

from service.adapters.base import DispatchContext
from service.api_v3 import AdapterError, encode_response
from service.lights import OTHER_PLAYBACK_KEYS, PENDANT_PLAYBACK_KEYS
from test_api_v3 import fake, request
import test_hue_stream as hue_stream
import test_lights_fake_v3 as lights_fake
import test_pendant_no_profile as no_profile
import test_v3_runtime_convergence as convergence


def expect(running, playing, program="rainbow"):
    return dict(running=running, playing=playing, program=program)


STOPPED, SCENE, EFFECT = expect(False, None), expect(True, "scene"), expect(True, "effect")
STALE = (409, {"error": "stale"})
BAD = (400, {"error": "bad-request"})


def in_a_child_process(timeout):
    """Run the test in a disposable process with a parent-enforced deadline, so
    a deadlock, including one in teardown such as runtime.close(), fails the
    test instead of stalling the gate (as ha_test_support.bounded_abort_tests).
    The private child flag is not an output or a credential."""
    def decorate(method):
        @wraps(method)
        def bounded(self):
            # File-based, so it is the same when this file runs as __main__.
            test = f"{type(self).__name__}.{method.__name__}"
            selector = f"{Path(__file__).name}::{test}"
            if os.environ.get("LIGHTYCON_A13_CHILD") == selector:
                return method(self)
            env = dict(os.environ, LIGHTYCON_A13_CHILD=selector, PYTHONDONTWRITEBYTECODE="1")
            try:
                run = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests",
                                      "-p", Path(__file__).name, "-k", test],
                                     cwd=Path(__file__).parent.parent, env=env, capture_output=True,
                                     text=True, timeout=timeout)
            except subprocess.TimeoutExpired:
                self.fail(f"deadlocked: the child exceeded its {timeout}-second deadline")
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertIn("Ran 1 test", run.stderr)
            self.assertNotIn("skipped", run.stderr)
        return bounded
    return decorate


def watching_first_attempt(api, thread):
    """Patch api.lock so that `thread`'s first blocking acquisition records
    whether another thread held the lock ("held") or not ("free")."""
    lock, seen, reached = api.lock, {}, threading.Event()

    class Watched:
        def acquire(self, blocking=True, timeout=-1):
            if blocking and threading.current_thread() is thread() and not reached.is_set():
                free = lock.acquire(blocking=False)
                seen["lock"] = "free" if free else "held"
                reached.set()
                if free:
                    return True
            return lock.acquire(blocking, timeout)

        def release(self):
            lock.release()

        def __enter__(self):
            return self.acquire()

        def __exit__(self, *exc):
            lock.release()

    return patch.object(api, "lock", Watched()), seen, reached


def drain_while_the_lock_is_held(test, runtime):
    """The post-request drain runs while a concurrent reader (a status GET)
    holds api.lock, so it skips every light and an A13 look stays queued."""
    original, held, release, ran = runtime.drain_intents, threading.Event(), threading.Event(), []

    def drain(**kwargs):
        if ran:
            return original(**kwargs)
        ran.append(True)
        api = runtime.api

        def reader():
            with api.lock:
                held.set()
                release.wait(5)
        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        test.assertTrue(held.wait(5))
        try:
            return original(**kwargs)
        finally:
            release.set()
            thread.join(5)
    return patch.object(runtime, "drain_intents", drain)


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
                             self.api.intents, self.api.house.status(), self.api._view(),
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

    @contextmanager
    def at_admission(self, action):
        """Run `action` once after admission, inside the Start's final critical
        section (state lock and controller permit held), before its final step."""
        original, fired = self.api._execute_post, []

        def wrapper(path, value, at, deadline):
            if not fired:
                fired.append(True)
                action()
            return original(path, value, at, deadline)

        with patch.object(self.api, "_execute_post", wrapper):
            yield
        self.assertEqual(fired, [True])

    def refusing_second_preflight(self, word="device-unreachable"):
        """The Start preflight after admission refuses with a set-C word."""
        original, calls = self.api.preflight, []

        def preflight(light, **kwargs):
            if kwargs.get("scene"):
                calls.append(True)
                if len(calls) == 2:
                    raise AdapterError(word)
            return original(light, **kwargs)
        return patch.object(self.api, "preflight", preflight)

    def strip_near_its_timer_end(self):
        self.control(dict(action="reset"))
        self.api, self.counters = self.runtime.api, {}
        self.ok("/api/settings", light="strip", duration=1)
        self.ok("/api/start", light="strip")
        self.runtime.advance(59)
        self.assertTrue(self.api.playbacks["strip"]["running"])  # the client's read
        self.assertEqual(self.writes("strip", 0), [])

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

    def due_during_admission_preflight(self, refusal=None):
        """Inside the Start's admission preflight the timer becomes due (within
        the deadline); that preflight may refuse."""
        original, calls = self.api.preflight, []

        def preflight(light, **kwargs):
            if kwargs.get("scene"):
                calls.append(True)
                if len(calls) == 1:
                    self.runtime.clock.advance(1.5)
                    if refusal:
                        raise AdapterError(refusal)
            return original(light, **kwargs)
        return patch.object(self.api, "preflight", preflight)

    def test_timer_end_due_during_preparation_is_stale_and_keeps_its_effects(self):
        # Wherever the timer falls due before the final step (admission
        # preflight, controller wait, or after admission under the lock), the
        # final step ends it and the mismatch wins, also over a set-C refusal
        # the Start would otherwise meet. An admission refusal is returned
        # before the final step and settles nothing (see below).
        due = lambda: self.runtime.clock.advance(1.5)
        for where in ("admission-preflight", "controller-wait", "admitted", "admitted+set-c"):
            with self.subTest(where=where), ExitStack() as hooks:
                self.strip_near_its_timer_end()
                if where == "admission-preflight":
                    hooks.enter_context(self.due_during_admission_preflight())
                elif where == "controller-wait":  # exactly at its end: due
                    hooks.enter_context(self.between(lambda: self.runtime.clock.advance(1)))
                else:
                    hooks.enter_context(self.at_admission(due))
                if where == "admitted+set-c":
                    hooks.enter_context(self.refusing_second_preflight())
                self.assertEqual(self.start("strip", SCENE), STALE)
                p = self.api.playbacks["strip"]
                self.assertEqual((p["running"], p["last_end"]["reason"], p["last_end"]["look"]),
                                 (False, "timer", "default"))
                # Its look: the synthetic engine drain after that POST sends it once.
                self.assertNotIn("timer_look", self.api.intents.get("strip", {}))
                self.assertEqual(self.writes("strip", 0), ["colour"])
                self.runtime.timers()  # the next tick
                self.assertEqual(self.writes("strip", 0), ["colour"])

    def test_a_deadline_spent_before_the_final_step_settles_nothing(self):
        # The timer falls due and the deadline passes: at admission, or right
        # at the final step. Either way 503, and the timer is left to its tick.
        late = lambda: self.runtime.clock.advance(3.1)
        for where in ("admitted", "final-step"):
            with self.subTest(where=where):
                self.strip_near_its_timer_end()
                if where == "admitted":
                    hook = self.at_admission(late)
                else:
                    original = self.api._press

                    def pressed(*args, **kwargs):  # after admission and its deadline check
                        late()  # the deadline passes before the final step's own check
                        return original(*args, **kwargs)
                    hook = patch.object(self.api, "_press", pressed)
                with hook:
                    self.assertEqual(self.start("strip", SCENE), (503, {"error": "deadline-exceeded"}))
                self.assertTrue(self.api.playbacks["strip"]["running"])  # due, left to maintenance
                self.assertNotIn("timer_look", self.api.intents.get("strip", {}))
                self.assertEqual(self.writes("strip", 0), [])
                self.runtime.timers()  # the next tick
                self.assertEqual(self.api.playbacks["strip"]["last_end"]["reason"], "timer")

    def test_admission_refusal_with_a_due_timer_settles_nothing(self):
        # The first comparison settles nothing: a timer that is due but not yet
        # ended still compares as running, and a refusal before the final step
        # leaves it to its own tick.
        refused = (503, {"error": "device-unreachable"})
        for due in ("at-entry", "during-admission-preflight"):
            with self.subTest(due=due):
                self.strip_near_its_timer_end()
                if due == "at-entry":
                    self.runtime.clock.advance(1.5)  # due, no tick yet
                    self.assertEqual(self.start("strip", STOPPED), STALE)  # still running locally
                    self.control(dict(action="fault", light="strip", kind="deadline-exceeded"))
                    self.assertEqual(self.start("strip", SCENE), (503, {"error": "deadline-exceeded"}))
                    self.control(dict(action="fault", light="strip", kind="none"))
                    hook = patch.object(self.api, "preflight", side_effect=AdapterError("device-unreachable"))
                else:
                    hook = self.due_during_admission_preflight("device-unreachable")
                with hook:
                    self.assertEqual(self.start("strip", SCENE), refused)
                self.assertTrue(self.api.playbacks["strip"]["running"])  # due, but left to its own timer path
                self.assertNotIn("timer_look", self.api.intents.get("strip", {}))
                self.assertEqual(self.writes("strip", 0), [])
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
        # Every writer of the tuple, between the two comparisons.
        def house():
            self.ok("/api/house/start", program="rainbow")

        def opted_out_of_a_running_house():
            self.ok("/api/lights/participation", light="strip", enabled=False)
            house()
            self.assertFalse(self.api.playbacks["strip"]["running"])

        start = lambda: self.ok("/api/start", light="strip")
        cases = (("settings", None, lambda: self.ok("/api/settings", light="strip", program="sea"), STOPPED),
                 ("house", None, house, STOPPED),
                 ("house-stop", house, lambda: self.ok("/api/house/stop", look="off"), SCENE),
                 ("stop", start, lambda: self.ok("/api/stop", light="strip", look="off"), SCENE),
                 ("effect", start, lambda: self.ok("/api/effects/play", light="strip", effect="wled:0"), SCENE),
                 ("failure-end", start, lambda: self.control(dict(action="fault", light="strip", kind="offline")), SCENE),
                 ("participation-join", opted_out_of_a_running_house,
                  lambda: self.ok("/api/lights/participation", light="strip", enabled=True), STOPPED))
        for name, setup, action, playback in cases:
            with self.subTest(action=name):
                self.control(dict(action="reset"))
                self.api, self.counters = self.runtime.api, {}
                self.ok("/api/scenes/target", id="rainbow", light="strip", target={"source": "self"})
                if setup:
                    setup()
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
        select_fallback = lambda: self.control(dict(action="fault", light="strip", kind="active-fallback"))
        cases = (("brightness", lambda: self.ok("/api/settings", light="strip", brightness=40), SCENE),
                 ("house-restart", lambda: self.ok("/api/house/start", program="rainbow"), SCENE),
                 ("away-and-back", away_and_back, STOPPED),
                 ("fallback-route-selected", select_fallback, STOPPED))
        for name, action, playback in cases:
            with self.subTest(action=name):
                self.control(dict(action="reset"))
                self.api, self.counters = self.runtime.api, {}
                if playback is SCENE:
                    self.house_strip()
                if action is select_fallback:
                    self.ok("/api/lights/connection", light="strip", mode="direct", fallback=True)
                with self.between(action):
                    self.assertEqual(self.start("strip", playback)[0], 200)
                self.assertTrue(self.api.playbacks["strip"]["running"])
                if action is select_fallback:  # it proceeded on the route selected meanwhile
                    strip = next(l for l in self.api.status()["lights"] if l["id"] == "strip")
                    self.assertEqual(strip["connection"]["active"], "home-assistant")

    # precedence and counters
    def test_mismatch_beats_set_c_and_equality_proceeds_to_it(self):
        self.control(dict(action="fault", light="strip", kind="offline"))
        unconditional = self.start("strip")
        self.assertNotEqual(unconditional[0], 200)
        self.assertEqual(self.start("strip", SCENE), STALE)
        self.assertEqual(self.start("strip", STOPPED), unconditional)

    def test_final_step_mismatch_beats_set_c_and_equality_proceeds_to_it(self):
        with self.refusing_second_preflight():
            unconditional = self.start("strip")
        self.assertEqual(unconditional, (503, {"error": "device-unreachable"}))
        with self.refusing_second_preflight():  # equal at the final step: that refusal
            self.assertEqual(self.start("strip", STOPPED), unconditional)
        before = None
        with self.refusing_second_preflight(), \
                self.between(lambda: self.ok("/api/settings", light="strip", program="sea")):
            self.assertEqual(self.start("strip", STOPPED), STALE)  # different: the refusal is never reached
        self.assertFalse(self.api.playbacks["strip"]["running"])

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
                counting, compared = self.counted_comparisons()
                with counting, patch.object(self.api, "_controller_permit", wait):
                    self.assertEqual(self.start("strip", playback), refused)
                self.assertEqual(fired, [True])
                self.assertEqual(compared, ["strip"])  # exactly one comparison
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
        # Also with two seconds of preparation between entry and acceptance:
        # an accepted conditional Start is stamped exactly like an unconditional
        # one (request entry), so replies, captures and state stay identical.
        other = fake.Runtime()
        self.addCleanup(other.close)

        def slow(runtime):
            original = runtime.api._controller_permit

            @contextmanager
            def wait(*args, **kwargs):
                runtime.clock.advance(2)
                with original(*args, **kwargs):
                    yield
            return patch.object(runtime.api, "_controller_permit", wait)

        steps = (("strip", STOPPED), ("strip", SCENE), ("pendant", STOPPED), ("area", STOPPED))
        for counter, (light, playback) in enumerate(steps, 1):
            with self.subTest(light=light, playback=playback):
                entered = self.runtime.clock()
                with slow(self.runtime):
                    plain = self.runtime.handle(request("/api/start", dict(contract_version=3, light=light), counter=counter))
                with slow(other):
                    conditional = other.handle(request("/api/start", dict(contract_version=3, light=light,
                                                                          expect_playback=playback), counter=counter))
                self.assertEqual(plain[0], 200)
                self.assertEqual(encode_response(plain[1]), encode_response(conditional[1]))
                self.assertEqual(self.runtime.capture(), other.capture())
                state = lambda api: deepcopy((api.playbacks, api.phase_at, api.generations, api.run_epochs, api.intents))
                self.assertEqual(state(self.api), state(other.api))
                self.assertEqual(self.runtime.clock().wall, entered.wall + 2)
                self.assertEqual((plain[1]["server_time"], self.api.playbacks[light]["started_at"]),
                                 (entered.wall, entered.wall))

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
        interleaved = []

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
                interleaved.append(runtime.handle(request("/api/settings", dict(
                    contract_version=3, light="strip", program="sea"), counter=1, client="00000000000000e7"))[0])
                return original(*args, **kwargs)
            return play_effect

        def maintenance(runtime, original):
            def play_effect(*args, **kwargs):
                # The old timer ends during the renewal's send (pre-existing).
                runtime.clock.advance(1.25)
                runtime.timers()
                interleaved.append(runtime.api.playbacks["strip"]["last_end"]["reason"])
                return original(*args, **kwargs)
            return play_effect

        expected = {"succeeds": (200, []), "definite-refusal": (503, []), "uncertain": (503, []),
                    "superseded": (503, []), "settings-during-send": (200, [200, 200]),
                    "maintenance-during-send": (503, ["timer", "timer"])}
        for name, effect in (("succeeds", succeeds), ("definite-refusal", definite),
                             ("uncertain", uncertain), ("superseded", superseded),
                             ("settings-during-send", settings), ("maintenance-during-send", maintenance)):
            with self.subTest(case=name):
                results = []
                del interleaved[:]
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
                # The interleaved action itself ran, with its expected result, in both.
                self.assertEqual((unconditional[1], interleaved), expected[name])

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

        counting, compared = self.counted_comparisons()
        with counting, patch.object(self.api, "_execute_post", late):
            self.assertEqual(self.start("strip", STOPPED), (503, {"error": "deadline-exceeded"}))
        self.assertEqual(fired, [True])
        self.assertEqual(compared, ["strip"])  # exactly one comparison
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
        self.assertNotIn("timer_look", self.api.intents.get("pendant", {}))
        self.runtime.timers()  # its own tick ends it, with its look
        self.assertEqual(self.api.playbacks["pendant"]["last_end"]["reason"], "timer")

    def queued_behind_busy_controller(self, light, *requests):
        """Queue `requests` (client, value) in order behind a busy controller,
        then release it; returns each client's reply."""
        owner = self.runtime.registry.get(light).config.adapter.credential_owner
        permit, results, threads = self.api.controller_permits[owner], {}, []

        def client(name, value):
            results[name] = self.api.handle(request("/api/start", dict(contract_version=3, light=light, **value),
                                                     counter=1, client=name))

        self.assertTrue(permit.acquire(timeout=5))  # the controller is busy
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

    def test_a_request_outliving_a_reset_touches_only_its_own_fixture(self):
        # The final step is a method of its own API: a request that outlives a
        # reset ends its old fixture's timer and never the replacement's.
        self.strip_near_its_timer_end()
        old_api, old_clock, started = self.api, self.runtime.clock, []

        def reset_and_start():
            old_clock.advance(1.5)  # the old run is due
            self.control(dict(action="reset"))
            self.api, self.counters = self.runtime.api, {}
            self.ok("/api/settings", light="strip", duration=1)
            self.ok("/api/start", light="strip")
            self.runtime.clock.advance(61)  # the new run is due too, awaiting its own tick
            started.append(self.snapshot())

        with self.between(reset_and_start):
            reply = old_api.handle(request("/api/start", dict(contract_version=3, light="strip",
                                                              expect_playback=SCENE), counter=9, client="00000000000000f6"))
        self.assertEqual(reply, STALE)  # within the old fixture: its own timer ended
        self.assertEqual(old_api.playbacks["strip"]["last_end"]["reason"], "timer")
        self.assertIsNot(self.runtime.api, old_api)
        self.assertEqual(self.snapshot(), started[0])  # the new run, timer and intents untouched
        self.assertTrue(self.api.playbacks["strip"]["running"])  # due, left to the new fixture's tick
        self.assertNotIn("timer_look", self.api.intents.get("strip", {}))
        self.assertEqual(self.writes("strip", 0), [])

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

        self.assertTrue(permit.acquire(timeout=5))  # the controller is busy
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

    # gate g1028i round 7, finding 2
    def drain_while_the_lock_is_held(self):
        return drain_while_the_lock_is_held(self, self.runtime)

    # gate g1028i rounds 7, 17, 22
    def test_a_large_fake_clock_advance_never_loses_a_look_left_by_the_final_step(self):
        for light in ("strip", "panels", "pendant"):
            for steps in ((1, 599), (600,)):
                with self.subTest(light=light, steps=steps):
                    self.control(dict(action="reset"))
                    self.api, self.counters = self.runtime.api, {}
                    self.ok("/api/start", light=light)
                    self.control(dict(action="advance", seconds=80))
                    self.ok("/api/settings", light=light, duration=1)  # its timer is due, not yet ended
                    self.assertTrue(self.api.playbacks[light]["running"])
                    adapter, sent = self.runtime.registry.get(light).adapter, []
                    original = adapter.set_power

                    def set_power(on, **kwargs):
                        sent.append(self.runtime.clock().mono)
                        return original(on, **kwargs)

                    with patch.object(adapter, "set_power", set_power):
                        left = self.runtime.clock().mono
                        with self.drain_while_the_lock_is_held():
                            self.assertEqual(self.start(light, SCENE), STALE)  # its final step ended the timer
                        self.assertIn("timer_look", self.api.intents[light])  # held across the first drain
                        for seconds in steps:
                            self.control(dict(action="advance", seconds=seconds))
                    self.assertEqual(sent, [left + 1])  # once, at the first tick
                    self.assertNotIn(light, self.api.intents)
                    # Accepted, not only attempted: the capture shows the write.
                    self.assertEqual([(e["operation"], e["at"]) for e in self.runtime.capture()["events"]
                                      if e["light"] == light and e["operation"] != "read" and e["at"] >= left],
                                     [("colour", left + 1)])

    def counted_comparisons(self):
        """Count the A13 tuple comparisons (_playback_tuple reads) on self.api."""
        original, compared = self.api._playback_tuple, []

        def counted(light):
            compared.append(light)
            return original(light)
        return patch.object(self.api, "_playback_tuple", counted), compared

    @contextmanager
    def watched_state_lock(self):
        """Record how another thread's first blocking acquisition of api.lock
        finds it: "free" (it then holds it) or "held" (it then waits)."""
        lock, here, seen, reached = self.api.lock, threading.current_thread(), {}, threading.Event()

        class Watched:
            def acquire(self, blocking=True, timeout=-1):
                if blocking and threading.current_thread() is not here and not reached.is_set():
                    free = lock.acquire(blocking=False)
                    seen["lock"] = "free" if free else "held"
                    reached.set()
                    if free:
                        return True
                return lock.acquire(blocking, timeout)

            def release(self):
                lock.release()

            def __enter__(self):
                return self.acquire()

            def __exit__(self, *exc):
                lock.release()

        with patch.object(self.api, "lock", Watched()):
            yield seen, reached

    def paused_with_a_worker(self, call, results, workers, seen, reached):
        """An action for a paused advance: start `call` on a worker and wait
        until it reaches the state lock. If it found the lock free, the pause
        does not exclude it, so let it finish before the advance resumes."""
        def action():
            worker = threading.Thread(target=lambda: results.append(call()), daemon=True)
            workers.append(worker)
            worker.start()
            self.assertTrue(reached.wait(5), "the worker never reached the state lock")
            if seen["lock"] == "free":
                worker.join(5)
        return action

    def look_recorder(self, adapter):
        sent, original = [], adapter.set_power

        def set_power(on, **kwargs):
            sent.append(self.runtime.clock().mono)
            return original(on, **kwargs)
        return sent, patch.object(adapter, "set_power", set_power)

    def due_during_an_advance(self, start, seconds=600):
        """The strip's timer is due when a concurrent advance reaches its tick;
        then `start` runs on its own thread. A keyed Start waits for the advance
        (control_permit). Returns its reply, the strip's state at that reply,
        and the strip's set_power times."""
        self.ok("/api/start", light="strip")
        self.control(dict(action="advance", seconds=80))
        self.ok("/api/settings", light="strip", duration=1)  # due since second 60, not yet applied
        adapter = self.runtime.registry.get("strip").adapter
        sent, recording = self.look_recorder(adapter)
        original, seen, workers = self.runtime.timers, [], []

        def run():
            reply = start()
            p = self.api.playbacks["strip"]
            seen.append((reply, p["running"], p["started_at"]))

        def tick():
            if not workers:
                workers.append(threading.Thread(target=run, daemon=True))
                workers[0].start()
                workers[0].join(0.3)
                self.assertTrue(workers[0].is_alive())  # it waits for the advance
            return original()

        with patch.object(self.runtime, "timers", tick), recording:
            self.control(dict(action="advance", seconds=seconds))
            workers[0].join(5)
            self.assertFalse(workers[0].is_alive())
        return seen[0], sent

    # gate g1028i rounds 17-18, 24
    def test_a_keyed_start_during_an_advance_waits_and_the_tick_sends_the_look_once(self):
        checked = self.runtime.clock().mono + 80
        # A 1 s advance: the keyed Start, entered at its tick, waits for it to end.
        (reply, running, _), sent = self.due_during_an_advance(lambda: self.start("strip", SCENE), seconds=1)
        self.assertEqual((reply, running), (STALE, False))  # its final step, after the tick ended the timer
        p = self.api.playbacks["strip"]
        self.assertEqual((p["running"], p["last_end"]["reason"]), (False, "timer"))
        self.assertEqual(sent, [checked + 1])  # once, at the first tick

    # gate g1028i round 17
    def test_an_expectation_of_stopped_is_accepted_once_the_tick_has_applied_the_end(self):
        # A due end not yet applied still reads as running at the first
        # comparison (as in production before its maintenance runs), so an
        # expectation of stopped is refused there and settles nothing. Once the
        # tick has applied the end, the same expectation is accepted.
        self.strip_near_its_timer_end()
        self.runtime.clock.advance(1.5)  # due, not yet applied
        self.assertEqual(self.start("strip", STOPPED), STALE)
        self.assertTrue(self.api.playbacks["strip"]["running"])
        self.runtime.timers()
        self.assertEqual(self.api.playbacks["strip"]["last_end"]["reason"], "timer")
        self.assertEqual(self.start("strip", STOPPED)[0], 200)
        p = self.api.playbacks["strip"]
        self.assertTrue(p["running"])
        self.assertGreater(p["ends_at"], self.runtime.clock().wall)

    # gate g1028i round 17, finding 3
    def test_a_reset_right_after_a_409_leaves_the_new_fixture_untouched(self):
        self.strip_near_its_timer_end()
        self.runtime.clock.advance(1.5)  # due, as during an advance's clock step
        original, reset = self.runtime.drain_intents, []

        def drain(**kwargs):  # the post-POST engine drain window
            if not reset:
                reset.append(True)
                self.runtime.reset()
            return original(**kwargs)

        with patch.object(self.runtime, "drain_intents", drain):
            reply = self.runtime.handle(request("/api/start", dict(
                contract_version=3, light="strip", expect_playback=SCENE), counter=1, client="00000000000000f7"))
        self.assertEqual((reply, reset), (STALE, [True]))  # never 500
        self.api = self.runtime.api
        p = self.api.playbacks["strip"]
        self.assertEqual((p["running"], p["last_end"]), (False, None))
        self.assertEqual(self.writes("strip", 0), [])  # nothing reached the new fixture

    # gate g1028i round 17, finding 2
    def test_a_settings_edit_after_a_409_never_ends_the_run_twice(self):
        self.strip_near_its_timer_end()
        self.runtime.clock.advance(1.5)
        self.assertEqual(self.start("strip", SCENE), STALE)
        self.ok("/api/settings", light="strip", round=61)  # a new generation, same run
        self.runtime.timers()
        self.runtime.timers()
        p = self.api.playbacks["strip"]
        self.assertEqual((p["running"], p["last_end"]["reason"], p["last_end"]["look"]), (False, "timer", "default"))
        self.assertEqual(self.writes("strip", 0), ["colour"])  # one end, one look

    # gate g1028i round 9, finding 2
    def test_an_ordinary_start_during_the_adapter_snapshot_read_is_unaffected(self):
        # As on origin/main: adapter snapshots are read before the state lock.
        self.ok("/api/settings", light="strip", duration=1)
        adapter = self.runtime.registry.get("strip").adapter
        sent, recording = self.look_recorder(adapter)
        results, workers, started = [], [], self.runtime.clock().mono
        first = next(iter(self.runtime.registry)).adapter
        snapshot, advancing = first.snapshot, threading.current_thread()
        with self.watched_state_lock() as (seen, reached):
            action, fired = self.paused_with_a_worker(
                lambda: self.start("strip"), results, workers, seen, reached), []

            def paused(*args, **kwargs):
                if not fired and threading.current_thread() is advancing:
                    fired.append(True)
                    action()  # a Start at virtual second 0, during the snapshot read
                return snapshot(*args, **kwargs)

            with patch.object(first, "snapshot", paused), recording:
                self.control(dict(action="advance", seconds=600))
                workers[0].join(5)
                self.assertFalse(workers[0].is_alive())
        self.assertEqual(fired, [True])
        self.assertEqual(seen, {"lock": "free"})
        self.assertEqual(results[0][0], 200)
        p = self.api.playbacks["strip"]
        self.assertEqual((p["running"], p["last_end"]["reason"]), (False, "timer"))
        self.assertEqual(sent, [started + 60])  # its one-minute timer's default look

    def strip_with_a_hue_look(self, kind):
        """Reset, and give the strip a Hue check_start over a stream holding a
        pending end look: the built-in stream, or an injected plain stream.
        Returns the stream, `pending()`, `replenish()`, `scanning(hook)` (runs
        `hook` inside the stream's look scan, before any removal) and the patch."""
        self.control(dict(action="reset"))
        self.api, self.counters = self.runtime.api, {}
        if kind == "built-in":
            hue, stream, codec, context = HueA13.seam(self)

            def replenish():
                with stream._lock:
                    stream._looks[hue_stream.AREA] = (hue, None)  # pending, not releasing

            def scanning(hook):
                class Scanned(dict):
                    def __contains__(self, area):  # drop_look's per-look area test
                        hook()
                        return super().__contains__(area)
                return patch.object(stream._bridge, "_areas", Scanned(stream._bridge._areas))
            pending = lambda: hue_stream.AREA in stream._looks
        else:
            class PlainStream:
                """An injected stream with only the plain look operations."""
                def __init__(self):
                    self.looks, self.scan = set(), lambda: None

                def drop_look(self, binding):
                    for look in list(self.looks):
                        self.scan()
                        self.looks.discard(look)

                def releasing(self, binding):
                    return False

            stream = PlainStream()
            hue = HueA13.injected(self, stream)
            replenish = lambda: stream.looks.add("pending")
            scanning = lambda hook: patch.object(stream, "scan", hook)
            pending = lambda: bool(stream.looks)
        replenish()
        adapter = self.runtime.registry.get("strip").adapter
        return stream, pending, replenish, scanning, patch.object(adapter, "check_start", hue.check_start, create=True)

    def drop_crossing_the_deadline(self, kind, conditional, cross):
        """One equal Start. At its final admission the look is replenished (both
        forms); with `cross`, the clock passes the deadline inside the look scan
        of its final preflight, before the look is removed."""
        stream, pending, replenish, scanning, hue_check = self.strip_with_a_hue_look(kind)
        armed = []

        def scan():
            if armed == [True]:
                armed.append("crossed")
                self.runtime.clock.advance(3.1)

        def admitted():
            replenish()
            if cross:
                armed.append(True)

        with hue_check, scanning(scan), self.at_admission(admitted):
            code, body = self.start("strip", STOPPED if conditional else None)
        self.assertEqual(armed, [True, "crossed"] if cross else [])
        return code, body if code != 200 else None, self.api.playbacks["strip"]["running"], pending()

    # gate g1028i round 10, finding 1 (contract A13 as amended in 8e547e5)
    def test_after_a_match_the_look_drop_and_deadline_equal_the_unconditional_start(self):
        expected = {False: (200, None, True, False),
                    True: (503, {"error": "deadline-exceeded"}, False, False)}  # look dropped, then 503
        for kind in ("built-in", "injected"):
            for cross in (False, True):
                with self.subTest(stream=kind, crosses_deadline=cross):
                    outcomes = [self.drop_crossing_the_deadline(kind, conditional, cross)
                                for conditional in (False, True)]
                    self.assertEqual(outcomes[1], outcomes[0])
                    self.assertEqual(outcomes[0], expected[cross])

    def strip_on_hue(self, *, look, last_visible=False):
        """Reset; the strip runs the shipped Hue adapter's check_start over its
        in-memory bridge. With `last_visible`, its selection is the last visible
        scene, so hiding it keeps the selection. With `look`,
        an off look is pending: its stream run ended and the release was seen
        inactive, not yet flushed. Returns (selection, queue_look, look_pending,
        flush), where flush() returns the OFF writes of the next release flush."""
        self.control(dict(action="reset"))
        self.api, self.counters = self.runtime.api, {}
        selection = self.api.playbacks["strip"]["settings"]["program"]
        if last_visible:
            programs = [p["id"] for p in self.api._view()["programs"]]
            for sid in programs[:-1]:
                self.ok("/api/scenes/hide", id=sid)
            selection = programs[-1]
            self.ok("/api/settings", light="strip", program=selection)
        hue, model, bridge, stream, codec = hue_stream.make_stream_seam(self)
        context = lambda: DispatchContext(model.clock().mono + 3, lambda: True)

        def queue_look(released=True):  # without `released`, the release stays pending
            self.assertIsNone(hue.apply_colours(hue_stream.frame_for(hue), start=True, context=context()).error)
            self.assertIsNone(hue.set_power(False, stop=True, context=context()).error)
            if released:
                model.idle()
                stream.observe({hue_stream.AREA: dict(status="inactive", active_streamer=None)})
            self.assertEqual(stream.releasing(hue.binding), not released)
            self.assertIn(hue_stream.AREA, stream._looks)

        def flush():
            before = len(model.commands)
            model.idle()  # the area is (or becomes) inactive; the release completes
            hue_stream.call(hue, "refresh", "health")
            return len(model.commands) - before

        if look:
            queue_look()
        hooked = patch.object(self.runtime.registry.get("strip").adapter, "check_start", hue.check_start, create=True)
        hooked.start()
        self.addCleanup(hooked.stop)
        self.writes_per_look = len(hue.binding.elements)
        return selection, queue_look, lambda: hue_stream.AREA in stream._looks, flush

    def look_outcome(self, conditional, case):
        """One Start in `case`; returns (reply, running, look pending, OFF writes
        on the next flush). The ordinary Start runs the same interleaving."""
        selection, queue_look, look_pending, flush = self.strip_on_hue(
            look=case != "a Stop during the wait", last_visible=case in ("hidden during the wait", "a Stop during the wait"))
        other = "fedcba9876543210"
        hide = lambda: self.ok("/api/scenes/hide", id=selection, client=other)

        def stop_then_hide():  # another client's Start and Stop queue a new off look
            self.ok("/api/start", light="strip", client=other)
            self.ok("/api/stop", light="strip", look="off", client=other)
            queue_look()
            hide()

        during = {"hidden during the wait": hide, "a Stop during the wait": stop_then_hide,
                  "stale at the final step": lambda: self.ok("/api/start", light="strip", client=other)}
        expect_playback = SCENE if case == "first-comparison mismatch" else expect(False, None, selection)
        with ExitStack() as stack:
            if case in during:
                stack.enter_context(self.between(during[case]))
            if case == "refused in the controller wait":
                stack.enter_context(patch.object(self.api, "_controller_permit",
                                                 side_effect=AdapterError("deadline-exceeded")))
            if case == "expired at entry":
                self.control(dict(action="fault", light="strip", kind="deadline-exceeded"))
            reply = self.start("strip", expect_playback if conditional else None)
        return (reply if reply[0] != 200 else 200), self.api.playbacks["strip"]["running"], look_pending(), flush()

    # gate g1028i round 14, findings 1 and 2 (contract A13 as amended in f29100c)
    def test_look_cancellation_equals_the_unconditional_start(self):
        expired = (503, {"error": "deadline-exceeded"})
        cases = {  # case: (ordinary outcome, conditional reply if it differs)
            "a pending look at entry": ((200, True, False, 0), None),
            "a Stop during the wait": ((BAD, False, True, "writes"), None),
            "hidden during the wait": ((BAD, False, False, 0), None),
            "stale at the final step": ((200, True, False, 0), STALE),
            "refused in the controller wait": ((expired, False, False, 0), None),
            "expired at entry": ((expired, False, True, "writes"), None),
        }
        for case, (ordinary, conditional_reply) in cases.items():
            with self.subTest(case=case):
                outcomes = [self.look_outcome(conditional, case) for conditional in (False, True)]
                expected = tuple(self.writes_per_look if v == "writes" else v for v in ordinary)
                self.assertEqual(outcomes[0], expected)
                if conditional_reply is None:
                    self.assertEqual(outcomes[1], outcomes[0])
                else:  # refused at its final step, after the preflight that cancelled the look
                    self.assertEqual(outcomes[1], (conditional_reply, True, False, 0))

    # gate g1028i round 15, finding 1 (contract A13 as clarified in 23d91b2)
    def test_a_final_mismatch_never_reaches_the_preflight_that_would_cancel_a_newer_look(self):
        # A restart matching a running scene; during its controller wait another
        # client stops the light, queuing an off look with its release pending.
        # The ordinary restart reaches its post-admission preflight, cancels the
        # look and refuses sync-unknown; the conditional one is refused at its
        # final comparison and never reaches that preflight, so the look stays.
        outcomes = []
        for conditional in (False, True):
            selection, queue_look, look_pending, flush = self.strip_on_hue(look=False)
            self.ok("/api/start", light="strip")
            other = "fedcba9876543210"

            def stop():
                self.ok("/api/stop", light="strip", look="off", client=other)
                queue_look(released=False)

            with self.between(stop):
                reply = self.start("strip", expect(True, "scene", selection) if conditional else None)
            outcomes.append((reply, self.api.playbacks["strip"]["running"], look_pending(), flush()))
        self.assertEqual(outcomes[0], ((503, {"error": "sync-unknown"}), False, False, 0))
        self.assertEqual(outcomes[1], (STALE, False, True, self.writes_per_look))

    # gate g1028i round 14 (contract A13 as amended in f29100c)
    def test_a_first_comparison_mismatch_leaves_the_look_untouched(self):
        outcome = self.look_outcome(True, "first-comparison mismatch")
        self.assertEqual(outcome, (STALE, False, True, self.writes_per_look))

    # gate g1028i round 14, finding 3
    def test_a_malformed_expectation_is_refused_without_waiting_for_the_state_lock(self):
        held, release = threading.Event(), threading.Event()

        def holder():
            with self.api.lock:
                held.set()
                release.wait(10)

        thread = threading.Thread(target=holder, daemon=True)
        thread.start()
        self.assertTrue(held.wait(5))
        try:
            started = time.monotonic()
            for value in (None, {}, dict(running=True, playing=None, program="rainbow")):
                with self.subTest(expect_playback=value):
                    self.assertEqual(self.post("/api/start", light="strip", expect_playback=value), BAD)
            self.assertEqual(self.post("/api/start", light=[], expect_playback=STOPPED), BAD)
            self.assertEqual(self.post("/api/start", light="UPPER!", expect_playback=STOPPED), BAD)
            self.assertEqual(self.runtime.handle(request("/api/start", dict(
                contract_version=2, light="strip", expect_playback=STOPPED), counter=99, client="0123456789abcdef")), BAD)
            self.assertLess(time.monotonic() - started, 1)  # promptly, not after the 3 s deadline
        finally:
            release.set()
            thread.join(5)

    # gate g1028i round 15, finding 4: pre-existing fake behaviour, unchanged
    def test_an_ordinary_timer_tick_keeps_origin_mains_behaviour_over_a_replaced_table(self):
        # No A13 request at all. The panels' and the strip's timers expire in one
        # tick; during the panels' look another client changes the strip's chosen
        # favourite (a library commit replaces the playback table) and restarts
        # the strip. As on origin/main, the tick continues over the table it
        # started with and ends the restarted strip, with one colour write.
        self.control(dict(action="reset"))
        self.api, self.counters = self.runtime.api, {}
        for light in ("panels", "strip"):
            self.ok("/api/settings", light=light, duration=1)
            self.ok("/api/start", light=light)
        self.runtime.advance(59)
        self.runtime.clock.advance(1.5)  # both due, neither ended yet
        panels, replies, since = self.runtime.registry.get("panels").adapter, [], self.runtime.clock().mono
        set_power = panels.set_power
        prefs = self.api._playback("strip", self.runtime.clock())
        other = next(str(i) for i in range(1, 7) if str(i) != prefs["chosen"])

        def look(on, **kwargs):
            if not replies:
                worker = threading.Thread(target=lambda: replies.extend((
                    self.post("/api/chosen", light="strip", chosen=other, client="fedcba9876543210"),
                    self.post("/api/start", light="strip", client="fedcba9876543210"))), daemon=True)
                worker.start()
                worker.join(5)
                self.assertFalse(worker.is_alive())
            return set_power(on, **kwargs)

        with patch.object(panels, "set_power", look):
            self.runtime.timers()
        self.assertEqual([code for code, _ in replies], [200, 200])
        p = self.api.playbacks["strip"]
        self.assertEqual((p["running"], (p["last_end"] or {}).get("reason")), (False, "timer"))
        self.assertEqual(self.writes("strip", since), ["colour"])

    def two_lights_expiring_with_a13_during_the_scan(self, *, settings_edit):
        """The panels' and the strip's timers expire at second 60. During the
        panels' look, in a tick run as a control action: a panels favourite
        change (a library commit replaces the playback table), then a
        conditional strip Start expecting the running scene, which waits for
        the tick (control_permit), optionally a strip settings edit, then a
        strip favourite change to CT 220."""
        self.control(dict(action="reset"))
        self.api, self.counters = self.runtime.api, {}
        for light in ("panels", "strip"):
            self.ok("/api/settings", light=light, duration=1)
            self.ok("/api/start", light=light)
        self.runtime.advance(59)
        self.runtime.clock.advance(1)  # both due at second 60, neither ended yet
        panels, strip = self.runtime.registry.get("panels").adapter, self.runtime.registry.get("strip").adapter
        replies, colours, since, other = [], [], self.runtime.clock().mono, "fedcba9876543210"
        panels_power, strip_power = panels.set_power, strip.set_power
        program = self.api.playbacks["strip"]["settings"]["program"]
        prefs = self.api._playback("panels", self.runtime.clock())
        panels_chosen = next(str(i) for i in range(1, 7) if str(i) != prefs["chosen"])

        def during():
            replies.append(self.post("/api/chosen", light="panels", chosen=panels_chosen, client=other))
            replies.append(self.post("/api/start", light="strip", client=other,
                                     expect_playback=expect(True, "scene", program)))
            if settings_edit:
                replies.append(self.post("/api/settings", light="strip", round=61, client=other))
            replies.append(self.post("/api/chosen", light="strip", chosen="2", client=other))  # CT 220

        workers = []

        def look(on, **kwargs):
            if not workers:
                workers.append(threading.Thread(target=during, daemon=True))
                workers[0].start()
                limit = time.monotonic() + 5
                while not replies and time.monotonic() < limit:  # the panels change, not keyed
                    time.sleep(.005)
                workers[0].join(0.3)
                self.assertTrue(workers[0].is_alive())  # its keyed Start waits for the tick
                self.assertEqual(len(replies), 1)
            return panels_power(on, **kwargs)

        def strip_look(on, **kwargs):
            colours.append(kwargs.get("colour"))
            return strip_power(on, **kwargs)

        with patch.object(panels, "set_power", look), patch.object(strip, "set_power", strip_look):
            self.control(dict(action="advance", seconds=0))  # the tick, as a control action
            workers[0].join(5)
            self.assertFalse(workers[0].is_alive())
        self.assertEqual([code for code, _ in replies], [200, 409] + [200] * (2 if settings_edit else 1))
        return colours, self.writes("strip", since), self.api.playbacks["strip"]

    # gate g1028i rounds 19, 24: the keyed Start cannot overlap the scan
    def test_a_timer_scan_never_ends_a_run_the_final_step_already_ended(self):
        for settings_edit in (False, True):  # a settings edit bumps the generation, not the run
            with self.subTest(settings_edit=settings_edit):
                colours, writes, p = self.two_lights_expiring_with_a13_during_the_scan(settings_edit=settings_edit)
                self.assertEqual(colours, [dict(ct=370)])  # exactly one strip look, the expiry colour
                self.assertEqual(writes, ["colour"])
                self.assertEqual((p["running"], p["last_end"]["reason"], p["last_end"]["look"]),
                                 (False, "timer", "default"))

    # gate g1028i round 21, finding 2
    def test_the_expiry_look_brightness_is_read_before_the_dispatch_releases_the_lock(self):
        # A brightness edit from 80 % to 20 % completes while the look's dispatch
        # has released the lock, before its command runs: the look keeps the
        # brightness read before it, as production's engine (Runtime.paint) does.
        self.strip_near_its_timer_end()
        self.assertEqual(self.api.playbacks["strip"]["settings"]["brightness"], 80)
        adapter, sent, edits = self.runtime.registry.get("strip").adapter, [], []
        set_power, dispatch = adapter.set_power, self.api.dispatch

        def released(light, command, **kwargs):
            def edited_first(context):  # the lock is released here
                if light == "strip" and not edits:
                    worker = threading.Thread(target=lambda: edits.append(self.post(
                        "/api/settings", light="strip", brightness=20, client="fedcba9876543210")), daemon=True)
                    worker.start()
                    worker.join(5)
                    self.assertFalse(worker.is_alive())
                return command(context)
            return dispatch(light, edited_first, **kwargs)

        def look(on, **kwargs):
            sent.append(kwargs.get("brightness"))
            return set_power(on, **kwargs)

        with patch.object(adapter, "set_power", look), \
                self.at_admission(lambda: self.runtime.clock.advance(1.5)):
            with patch.object(self.api, "dispatch", released):
                self.assertEqual(self.start("strip", SCENE), STALE)
        self.assertEqual(edits[0][0], 200)
        self.assertEqual(self.api.playbacks["strip"]["settings"]["brightness"], 20)
        self.assertEqual(sent, [round(80 * 254 / 100)])  # 203, read under the lock before dispatch

    # gate g1028i round 16, finding 2: no keyed request at all
    def test_an_ordinary_start_paused_during_a_large_advance_keeps_origin_mains_clock(self):
        # An ordinary strip Start pauses right after its final preflight, under
        # the state lock. A concurrent 600 s advance moves the clock (to its
        # first coalesced tick) before it waits for that lock, as on origin/main:
        # the Start then misses its deadline, 503, and the strip stays stopped.
        original, calls, paused, resume = self.api.preflight, [], threading.Event(), threading.Event()

        def preflight(light, **kwargs):
            result = original(light, **kwargs)
            if light == "strip" and kwargs.get("scene"):
                calls.append(True)
                if len(calls) == 2:  # the final preflight, inside the Start's critical section
                    paused.set()
                    resume.wait(10)
            return result

        entered, results = self.runtime.clock().mono, {}
        with patch.object(self.api, "preflight", preflight):
            starter = threading.Thread(target=lambda: results.update(start=self.start("strip")), daemon=True)
            starter.start()
            self.assertTrue(paused.wait(5))
            advancer = threading.Thread(target=lambda: results.update(advance=self.runtime.handle(
                request("/__fake/control", dict(action="advance", seconds=600), counter=None))), daemon=True)
            advancer.start()
            limit = time.monotonic() + 5
            while self.runtime.clock().mono < entered + 3 and time.monotonic() < limit:
                time.sleep(.005)
            moved = self.runtime.clock().mono - entered
            resume.set()
            starter.join(5)
            advancer.join(10)
        self.assertFalse(starter.is_alive() or advancer.is_alive())
        self.assertGreaterEqual(moved, 3)  # the clock moved while the Start held the lock
        self.assertEqual(results["start"], (503, {"error": "deadline-exceeded"}))
        self.assertEqual(results["advance"], (200, {"ok": True}))
        self.assertFalse(self.api.playbacks["strip"]["running"])

    def final_mismatch(self):
        with self.between(lambda: self.ok("/api/settings", light="strip", program="sea")):
            return self.start("strip", STOPPED)

    def refused_waiting(self):
        with patch.object(self.api, "_controller_permit", side_effect=AdapterError("deadline-exceeded")):
            return self.start("strip", STOPPED)

    def expired(self):
        self.control(dict(action="fault", light="strip", kind="deadline-exceeded"))
        return self.start("strip", STOPPED)

    def test_f6_expired_conditional_start_still_reports_an_observable_mismatch(self):
        self.control(dict(action="fault", light="strip", kind="deadline-exceeded"))
        expired = (503, {"error": "deadline-exceeded"})
        self.assertEqual(self.start("strip"), expired)
        self.assertEqual(self.start("strip", SCENE), STALE)
        self.assertEqual(self.start("strip", STOPPED), expired)
        self.assertFalse(self.api.playbacks["strip"]["running"])
        # Equal and expired is the unconditional answer, also for a hidden selection.
        self.ok("/api/scenes/hide", id="sea")
        with self.api.lock:
            self.api.playbacks["strip"]["settings"]["program"] = "sea"
        self.assertEqual(self.start("strip"), expired)
        self.assertEqual(self.start("strip", expect(False, None, "sea")), expired)
        self.assertEqual(self.start("strip", STOPPED), STALE)

    def test_f6_never_commits_after_the_deadline_passes_during_the_final_step(self):
        original = self.api._settle_timer

        def slow(light, at):
            original(light, at)
            self.runtime.clock.advance(3.1)

        with patch.object(self.api, "_settle_timer", slow):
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

class RuntimeA13(unittest.TestCase):
    """The real Runtime/RuntimeAPI with a no-profile pendant on fake MQTT."""
    setUp = convergence.RuntimeConvergence.setUp
    runtime = convergence.RuntimeConvergence.runtime
    post = convergence.RuntimeConvergence.post
    pendant_runtime = convergence.RuntimeConvergence.pendant_runtime
    paint_no_profile_frames = convergence.RuntimeConvergence.paint_no_profile_frames
    playing = no_profile.NoProfilePendant.playing
    command = no_profile.NoProfilePendant.command
    stopped_idle = no_profile.NoProfilePendant.stopped_idle

    def bounded(self, call):
        """Run a request on its own thread: a deadlock fails instead of hanging.
        Every test using it runs in_a_child_process, so teardown is bounded too."""
        result = []
        thread = threading.Thread(target=lambda: result.append(call()), daemon=True)
        thread.start()
        thread.join(10)
        self.assertFalse(thread.is_alive(), "A13 final step deadlocked")
        return result[0]

    def between(self, runtime, action):
        """Run `action` once at the controller-permit wait: after the first
        compare, before the final step, with no lock held (as a scheduler tick)."""
        original, fired = runtime.api._controller_permit, []

        @contextmanager
        def wrapper(*args, **kwargs):
            if not fired:
                fired.append(True)
                action()
            with original(*args, **kwargs):
                yield
        return patch.object(runtime.api, "_controller_permit", wrapper)

    def at_admission(self, runtime, action):
        """Run `action` once after admission, inside the Start's final critical
        section (state lock and controller permit held), before its final step."""
        original, fired = runtime.api._execute_post, []

        def wrapper(path, value, at, deadline):
            if not fired:
                fired.append(True)
                action()
            return original(path, value, at, deadline)
        return patch.object(runtime.api, "_execute_post", wrapper)

    @in_a_child_process(timeout=60)
    def test_a_profiled_detection_waiting_for_the_lock_acts_as_for_an_unconditional_start(self):
        # The profiled callback applies its summary under api.lock (existing
        # path, unchanged). One that arrives during the Start's final critical
        # section waits for the lock and then ends the run that committed
        # meanwhile, with or without the key (as on origin/main): the final
        # step neither takes nor waits for it.
        from service.adapters.pendant import ForeignSummary
        for state in ("idle", "running"):
            outcomes = []
            for conditional in (False, True):
                with self.subTest(state=state, conditional=conditional):
                    runtime, adapter, mqtt = self.pendant_runtime(recovery_profile=True)
                    try:
                        if state == "running":
                            self.assertEqual(self.post(runtime, "/api/start")[0], 200)
                            for _ in range(3):
                                self.clock.advance(1)
                                runtime.paint("pendant")
                            self.assertTrue(adapter._owned)
                            self.clock.advance(1.5)  # outside the own-output window
                        paho = []

                        def detection():
                            if state == "running":  # the adapter's own notification pair
                                self.command(adapter, mqtt.clients[-1], dict(state="OFF"))
                            else:
                                runtime.pendant_foreign_summary(ForeignSummary("up", "OFF", False, self.clock().mono))
                                runtime.foreign("pendant")

                        watching, seen, reached = watching_first_attempt(runtime.api, lambda: paho[0] if paho else None)

                        def arrives():
                            paho.append(threading.Thread(target=detection, daemon=True))
                            paho[-1].start()
                            # The callback has reached api.lock, which this Start holds.
                            self.assertTrue(reached.wait(5), "the callback never reached api.lock")
                            self.assertEqual(seen, {"lock": "held"})

                        playback = SCENE if state == "running" else STOPPED
                        start = dict(expect_playback=playback) if conditional else {}
                        with watching, self.at_admission(runtime, arrives):
                            reply = self.bounded(lambda: self.post(runtime, "/api/start", **start))
                        paho[0].join(5)
                        self.assertFalse(paho[0].is_alive())
                        runtime.process_events()
                        p = runtime.api.playbacks["pendant"]
                        outcomes.append((reply[0], reply[1]["running"], p["running"], (p["last_end"] or {}).get("reason")))
                    finally:
                        runtime.close()
            self.assertEqual(outcomes[1], outcomes[0])
            self.assertEqual(outcomes[0], (200, True, False, "foreign"))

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

    @in_a_child_process(timeout=60)
    def test_the_final_step_takes_no_foreign_event(self):
        # Ends queued when the final step runs stay queued, in order, for the
        # existing delivery path and its fences - accepted or refused.
        for outcome in ("accepted", "refused"):
            with self.subTest(outcome=outcome):
                runtime, adapter, client = self.playing()
                generation = runtime.api.generations["pendant"]
                queued, sizes, compared = [("pendant", generation - 1), ("pendant", generation)], [], []
                settle, compare = runtime.api._settle_timer, runtime.api._compare_playback

                def settled(light, at):
                    sizes.append(runtime.events.qsize())  # at the final step
                    return settle(light, at)

                def compared_twice(light, expect):
                    if expect is not None:
                        compared.append(expect)
                        if outcome == "refused" and len(compared) == 2:
                            raise AdapterError("stale")
                    return compare(light, expect)

                with self.at_admission(runtime, lambda: [runtime.events.put(event) for event in queued]), \
                        patch.object(runtime.api, "_settle_timer", settled), \
                        patch.object(runtime.api, "_compare_playback", compared_twice):
                    reply = self.bounded(lambda: self.post(runtime, "/api/start", expect_playback=SCENE))
                self.assertEqual(reply[0], 200 if outcome == "accepted" else 409)
                self.assertEqual((sizes, len(compared)), ([2], 2))
                left = []
                while not runtime.events.empty():
                    left.append(runtime.events.get_nowait())
                self.assertEqual(left, queued)  # untouched, in order
                for event in left:
                    runtime.events.put(event)
                runtime.process_events()  # the existing path, with its existing fences
                p = runtime.api.playbacks["pendant"]
                if outcome == "accepted":
                    self.assertTrue(p["running"])  # both ends predate the accepted run
                else:  # exactly as without the refused request
                    self.assertEqual((p["running"], p["last_end"]["reason"]), (False, "foreign"))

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
                # A generic end carries the generation the engine owns, so it
                # can end the accepted run only once the engine has painted it.
                runtime.paint("pendant")
                runtime.foreign("pendant")
                return
            from service.adapters.pendant import ForeignSummary

            entered = threading.Event()

            def detection():
                entered.set()  # then it waits for api.lock, which this Start still holds
                runtime.pendant_foreign_summary(ForeignSummary("up", "OFF", False, self.clock().mono))
                runtime.foreign("pendant")
            paho.append(threading.Thread(target=detection, daemon=True))
            paho[-1].start()
            self.assertTrue(entered.wait(5))

        def begin(*args, **kwargs):
            result = original(*args, **kwargs)
            if source == "profiled":
                deliver()  # the Start is the light's current operation now
            return result

        start = dict(expect_playback=SCENE) if conditional else {}
        before = deepcopy(runtime.api.playbacks["pendant"]["last_end"])
        with patch.object(runtime.api, "begin", begin):
            reply = self.bounded(lambda: self.post(runtime, "/api/start", **start))
        if source == "generic":
            deliver()  # right after the reply, at the engine's first paint of the run
        for thread in paho:
            thread.join(5)
            self.assertFalse(thread.is_alive())
        runtime.process_events()
        p = runtime.api.playbacks["pendant"]
        ended = p["last_end"]["reason"] if p["last_end"] != before else None
        return reply[0], reply[1]["running"], p["running"], ended

    @in_a_child_process(timeout=60)
    def test_an_end_after_acceptance_acts_as_after_an_unconditional_start(self):
        for source in ("generic", "profiled"):
            with self.subTest(source=source):
                outcomes = [self.late_end_outcome(source, conditional) for conditional in (False, True)]
                self.assertEqual(outcomes[1], outcomes[0])
                # Both runs started, then the delivered end stopped each (round 7, finding 4).
                self.assertEqual(outcomes[0], (200, True, False, "foreign"))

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

    def queued_detection(self, runtime, profile, *, lock_held=False):
        """Start one detection on its own thread: its summary is queued (no
        profile) or waits for api.lock (profile); its generic notification
        waits for `resume`. With `lock_held` (profile only), return only once
        the callback has attempted api.lock and found it held."""
        from service.adapters.pendant import ForeignSummary
        entered, resume, threads = threading.Event(), threading.Event(), []

        def detection():
            entered.set()
            runtime.pendant_foreign_summary(ForeignSummary("up", "OFF", False, self.clock().mono))
            resume.wait(5)
            runtime.foreign("pendant")

        thread = threading.Thread(target=detection, daemon=True)
        threads.append(thread)
        watching, seen, reached = watching_first_attempt(runtime.api, lambda: threads[0])
        with watching:
            thread.start()
            self.assertTrue(entered.wait(5))
            if profile and lock_held:
                self.assertTrue(reached.wait(5), "the callback never reached api.lock")
                self.assertEqual(seen, {"lock": "held"})
        deadline = time.monotonic() + 2
        while not profile and runtime.events.empty() and time.monotonic() < deadline:
            time.sleep(.005)
        return thread, resume

    @in_a_child_process(timeout=60)
    def test_a_start_refused_at_its_final_step_leaves_a_queued_detection_untouched(self):
        # A detection arrives while a conditional Start is in its final
        # critical section; the Start is refused there. It took nothing: the
        # summary and its later generic notification act exactly as without it.
        for profile in (True, False):
            outcomes = []
            for conditional in (False, True):
                with self.subTest(profile=profile, conditional=conditional):
                    runtime, adapter, mqtt = self.pendant_runtime(recovery_profile=profile)
                    held = []
                    try:
                        if conditional:
                            original, compared = runtime.api._compare_playback, []
                            epoch = runtime.api.run_epochs["pendant"]

                            def compare(light, expect):
                                if expect is not None:
                                    compared.append(expect)
                                    if len(compared) == 2:  # equal first, different at the final step
                                        raise AdapterError("stale")
                                return original(light, expect)

                            with self.at_admission(runtime, lambda: held.append(
                                    self.queued_detection(runtime, profile, lock_held=True))), \
                                    patch.object(runtime.api, "_compare_playback", compare):
                                reply = self.bounded(lambda: self.post(runtime, "/api/start", expect_playback=STOPPED))
                            self.assertEqual(reply, STALE)
                            if not profile:  # still queued as it arrived, right after the refusal
                                event = runtime.events.get_nowait()
                                self.assertEqual((event[0], event[1], len(event)), ("pendant", epoch, 4))
                                self.assertTrue(runtime.events.empty())
                                runtime.events.put(event)
                        else:
                            held.append(self.queued_detection(runtime, profile))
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

    def near_the_timer_end(self):
        runtime, adapter, client = self.playing()
        self.assertEqual(self.post(runtime, "/api/settings", duration=1)[0], 200)
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        ends = runtime.api.playbacks["pendant"]["ends_at"]
        while self.clock().wall < ends - 2:  # keep painting, and health fresh, until near the end
            self.paint_no_profile_frames(runtime, adapter, client, 1)
        self.clock.advance(ends - 1 - self.clock().wall)
        self.assertEqual(adapter.truth().state, "ready")
        self.assertTrue(runtime.api.playbacks["pendant"]["running"])
        return runtime, adapter, client

    @in_a_child_process(timeout=60)
    def test_runtime_final_step_settles_due_timer_without_io(self):
        runtime, adapter, client = self.near_the_timer_end()
        before = len(client.calls)
        # Falls due after admission, with the state lock held up to the final
        # step: periodic maintenance cannot have ended it first.
        with self.at_admission(runtime, lambda: self.clock.advance(1.5)):
            reply = self.bounded(lambda: self.post(runtime, "/api/start", expect_playback=SCENE))
        self.assertEqual(reply, STALE)
        self.assertEqual(len(client.calls), before)  # no transport call in the final step
        p = runtime.api.playbacks["pendant"]
        self.assertFalse(p["running"])
        self.assertEqual((p["last_end"]["reason"], p["last_end"]["look"]), ("timer", "default"))
        self.assertEqual(runtime.api.intents["pendant"]["timer_look"], "default")  # its look keeps its path

    @in_a_child_process(timeout=60)
    def test_the_final_step_ends_a_timer_exactly_as_maintenance_does(self):
        outcomes, reserved = [], []
        for by in ("maintenance", "final-step"):
            with self.subTest(by=by):
                runtime, adapter, client = self.near_the_timer_end()
                api = runtime.api
                generation, epoch = api.generations["pendant"], api.run_epochs["pendant"]
                adapter_generation = adapter.snapshot().generation

                def due():
                    self.clock.advance(1.5)
                    if by == "maintenance":
                        api._runtime_capture()  # what maintain() runs under this lock

                with self.at_admission(runtime, due):
                    self.assertEqual(self.bounded(lambda: self.post(runtime, "/api/start", expect_playback=SCENE)), STALE)
                with api.lock:
                    p, intent = api.playbacks["pendant"], deepcopy(api.intents["pendant"])
                    intent["generation"] -= generation
                    reserved.append(intent.pop("_a13_settled", None))
                    outcomes.append((p["running"], p["started_at"], p["ends_at"], p["last_end"]["reason"],
                                     p["last_end"]["look"], round(p["last_end"]["at"] - self.clock().wall, 6),
                                     p["now"]["sent"], p["now"]["interval"], intent,
                                     api.generations["pendant"] - generation, api.run_epochs["pendant"] - epoch,
                                     adapter.snapshot().generation - adapter_generation,
                                     round(api.phase_at["pendant"] - self.clock().mono, 6)))
        self.assertEqual(outcomes[0], outcomes[1])
        self.assertEqual(outcomes[0][:5], (False, None, None, "timer", "default"))
        self.assertEqual(reserved, [None, True])  # only the step's look is reserved for its tick

    # gate g1028i round 8, finding 3
    @in_a_child_process(timeout=60)
    def test_take_intents_drains_a_maintenance_look_and_keeps_a_final_step_look(self):
        for by in ("maintenance", "final-step"):
            with self.subTest(by=by):
                runtime, adapter, client = self.near_the_timer_end()
                api = runtime.api
                if by == "maintenance":  # an ordinary Start, then maintenance expiry
                    with api.lock:
                        self.clock.advance(1.5)
                        api._runtime_capture()
                        record = deepcopy(api.intents["pendant"])
                        self.assertEqual(api.take_intents(), [record])  # as on origin/main
                        self.assertEqual(api.intents, {})
                    self.assertNotIn("_a13_settled", record)
                    continue
                with self.at_admission(runtime, lambda: self.clock.advance(1.5)):
                    self.assertEqual(self.bounded(lambda: self.post(runtime, "/api/start", expect_playback=SCENE)), STALE)
                with api.lock:
                    record = deepcopy(api.intents["pendant"])
                    self.assertEqual(api.take_intents(), [])
                    self.assertEqual(api.intents, {"pendant": record})  # kept for its own tick
                self.assertIn("timer_look", record)
                self.assertNotIn("_a13_settled", json.dumps(api.status()))

    def fake_due_timer_sequence(self, chosen):
        """The fake: the reviewer's sequence on the pendant (see below)."""
        fixture, numbers = fake.Runtime(), iter(range(1, 100))
        self.addCleanup(fixture.close)
        post = lambda path, **value: fixture.handle(request(path, dict(contract_version=3, **value),
                                                            counter=next(numbers)))
        adapter, colours = fixture.registry.get("pendant").adapter, []
        set_power, self.fake_brightness = adapter.set_power, []
        record = patch.object(adapter, "set_power", lambda on, **kwargs: (
            colours.append(kwargs.get("colour")), self.fake_brightness.append(kwargs.get("brightness")),
            set_power(on, **kwargs))[2])
        self.assertEqual(post("/api/start", light="pendant")[0], 200)
        fixture.advance(80)
        self.assertEqual(post("/api/settings", light="pendant", duration=1)[0], 200)  # due now
        since = fixture.clock().mono
        with record:
            # The engine is busy right after this POST (a skipped light stays due).
            with patch.object(fixture, "drain_intents", lambda **kwargs: None):
                stale = post("/api/start", light="pendant", expect_playback=SCENE)
            status = fixture.handle(request("/api/status"))[1]["lights"][0]["playback"]
            self.assertEqual(post("/api/chosen", light="pendant", chosen=chosen)[0], 200)
            fixture.advance(1)  # the next tick's engine drain sends the queued look
            replacement = fixture.api._playback("pendant", fixture.clock())["favourites"][int(chosen) - 1]["colour"]
            self.assertNotEqual(colours, [replacement])  # the look did not take the new favourite
            fresh = post("/api/start", light="pendant", expect_playback=STOPPED)[0]
        # Accepted writes only: the capture records what the adapter accepted.
        accepted = [e["operation"] for e in fixture.capture()["events"]
                    if e["light"] == "pendant" and e["operation"] != "read" and e["at"] >= since]
        self.assertEqual(accepted, ["colour"])  # exactly one: the expiry look
        return stale, (status["running"], (status["last_end"] or {}).get("reason")), colours, fresh

    # gate g1028i rounds 17-18: the fake settles as the producer does
    @in_a_child_process(timeout=60)
    def test_the_fakes_due_timer_sequence_equals_the_runtimes(self):
        # Start, 80 s, duration 1 min (the timer is due now), then a conditional
        # Start expecting the running scene: 409. A GET shows the run ended by
        # its timer. The favourite changes after the refusal and before the look
        # goes out: the look keeps its expiry colour. A fresh Start expecting
        # stopped is accepted.
        runtime, adapter, client = self.playing()
        prefs = runtime.api._playback("pendant", self.clock())
        expiry = prefs["favourites"][int(prefs["chosen"]) - 1]["colour"]
        chosen = next(str(i) for i in range(1, 7) if prefs["favourites"][i - 1]["colour"] != expiry)
        target = self.clock().wall + 80
        while self.clock().wall < target:  # keep painting, and health fresh
            self.paint_no_profile_frames(runtime, adapter, client, 1)
        colours, set_power = [], adapter.set_power
        self.assertEqual(self.post(runtime, "/api/settings", duration=1)[0], 200)
        with patch.object(adapter, "set_power", lambda on, **kwargs: (
                colours.append(kwargs.get("colour")), set_power(on, **kwargs))[1]):
            stale = self.bounded(lambda: self.post(runtime, "/api/start", expect_playback=SCENE))
            status = runtime.api.status()["lights"][0]["playback"]
            self.assertEqual(self.post(runtime, "/api/chosen", chosen=chosen)[0], 200)
            before = len(client.calls)
            runtime.paint("pendant")  # the engine sends the look
            sent = client.calls[before:]
            fresh = self.post(runtime, "/api/start", expect_playback=STOPPED)[0]
        produced = stale, (status["running"], status["last_end"]["reason"]), colours, fresh
        self.assertEqual(produced, (STALE, (False, "timer"), [expiry], 200))
        # Accepted on the wire: both lamps get the expiry look, CT 370.
        self.assertEqual([(topic, payload["state"], payload.get("color_temp")) for topic, payload, _ in sent],
                         [(topic + "/set", "ON", 370) for topic in adapter._binding.topics])
        self.assertEqual(self.fake_due_timer_sequence(chosen), produced)
        # The same look brightness: the saved 80 % on both.
        self.assertEqual({payload["brightness"] for _, payload, _ in sent}, {203})
        self.assertEqual(self.fake_brightness, [203])
        self.assertEqual(expiry, dict(ct=370))

    @in_a_child_process(timeout=60)
    def test_a_foreign_end_applied_during_preparation_is_stale(self):
        # Observed = applied by the producer's existing event processing (here
        # a scheduler tick during the controller wait) before the final step.
        for source in ("no-profile-set", "on-foreign"):
            with self.subTest(source=source):
                runtime, adapter, client = self.playing()
                self.clock.advance(1.5)  # outside the own-output window
                inject = ((lambda: self.command(adapter, client, dict(state="OFF"))) if source == "no-profile-set"
                          else (lambda: runtime.foreign("pendant")))
                before = len(client.calls)
                with self.between(runtime, lambda: (inject(), runtime.process_events())):
                    reply = self.bounded(lambda: self.post(runtime, "/api/start", expect_playback=SCENE))
                self.assertEqual(reply, STALE)
                self.assertEqual(len(client.calls), before)
                ended = runtime.api.playbacks["pendant"]["last_end"]
                self.assertFalse(runtime.api.playbacks["pendant"]["running"])
                self.assertEqual((ended["reason"], ended["look"]), ("foreign", "none"))
                self.assertTrue(runtime.events.empty())
                self.assertFalse(adapter._foreign_frame_pending)

    @in_a_child_process(timeout=60)
    def test_a_foreign_end_still_queued_at_the_final_step_acts_as_for_an_unconditional_start(self):
        # Not yet applied = not yet observed, as for any status reader: the
        # Start is accepted and the queued end meets its existing fence.
        for source in ("no-profile-set", "on-foreign"):
            outcomes = []
            for conditional in (False, True):
                with self.subTest(source=source, conditional=conditional):
                    runtime, adapter, client = self.playing()
                    self.clock.advance(1.5)  # outside the own-output window
                    inject = ((lambda: self.command(adapter, client, dict(state="OFF"))) if source == "no-profile-set"
                              else (lambda: runtime.foreign("pendant")))
                    queued, before = [], deepcopy(runtime.api.playbacks["pendant"]["last_end"])
                    start = dict(expect_playback=SCENE) if conditional else {}
                    with self.between(runtime, lambda: (inject(), queued.append(runtime.events.qsize()))):
                        reply = self.bounded(lambda: self.post(runtime, "/api/start", **start))
                    left = runtime.events.qsize()  # the Start itself took none
                    runtime.process_events()
                    p = runtime.api.playbacks["pendant"]
                    outcomes.append((reply[0], reply[1]["running"], queued[0], left, p["running"],
                                     p["last_end"] == before, runtime.events.empty(),
                                     adapter._foreign_frame_pending))
            self.assertEqual(outcomes[1], outcomes[0])
            self.assertEqual(outcomes[0][:2], (200, True))
            self.assertEqual(outcomes[0][2], outcomes[0][3])
            self.assertGreater(outcomes[0][2], 0)
            self.assertTrue(outcomes[0][4])  # the fenced end does not end the accepted run

    def test_an_off_paused_in_its_snapshot_stays_fenced_out_by_a_start(self):
        # Gate round 6, finding 1: the no-profile summary reads its run epoch
        # before the adapter snapshot, so an OFF that predates a Start cannot
        # end it. Identical with and without the key.
        from service.adapters.pendant import ForeignSummary
        outcomes = []
        for conditional in (False, True):
            with self.subTest(conditional=conditional):
                runtime, adapter, client = self.stopped_idle()  # painted, then stopped
                paused, resume, original, threads = threading.Event(), threading.Event(), adapter.snapshot, []

                def snapshot():
                    if threading.current_thread() in threads:
                        paused.set()
                        resume.wait(5)
                    return original()

                def detection():
                    runtime.pendant_foreign_summary(ForeignSummary("up", "OFF", False, self.clock().mono))
                    runtime.foreign("pendant")

                with patch.object(adapter, "snapshot", snapshot):
                    threads.append(threading.Thread(target=detection, daemon=True))
                    threads[0].start()
                    self.assertTrue(paused.wait(5))
                    start = dict(expect_playback=STOPPED) if conditional else {}
                    try:
                        self.assertEqual(self.post(runtime, "/api/start", **start)[0], 200)
                    finally:
                        resume.set()
                        threads[0].join(5)
                self.assertFalse(threads[0].is_alive())
                runtime.process_events()
                p = runtime.api.playbacks["pendant"]
                outcomes.append((p["running"], p["last_end"]["reason"]))
        self.assertEqual(outcomes, [(True, "user")] * 2)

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
    """Through the fake's real HTTP parser and handler, as a reader would, using
    bytes (the HTTPParserTests fixture): no socket is bound."""

    def setUp(self):
        self.runtime = fake.Runtime()
        self.addCleanup(self.runtime.close)

    wire = lights_fake.HTTPParserTests.wire

    def call(self, value, counter, *, path="/api/start"):
        body = json.dumps(value).encode()
        code, _, reply = self.wire(
            f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Farbspiel: 1\r\n"
            f"Content-Type: application/json\r\nX-Farbspiel-Op: 0123456789abcdef.{counter}\r\n"
            f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        return code, json.loads(reply)

    def keyed(self, light, counter, playback=SCENE):
        return dict(contract_version=3, light=light, expect_playback=playback), counter

    def due_light(self, light):
        """A fresh fixture: `light` started, and at second 80 its duration set to
        one minute, so its timer is due and not yet ended. Returns the time."""
        self.runtime = fake.Runtime()
        self.addCleanup(self.runtime.close)
        self.assertEqual(self.call(dict(contract_version=3, light=light), 1)[0], 200)
        self.runtime.advance(80)
        self.assertEqual(self.call(dict(contract_version=3, light=light, duration=1), 2, path="/api/settings")[0], 200)
        self.assertTrue(self.runtime.api.playbacks[light]["running"])
        return self.runtime.clock().mono

    def running_light(self, light):
        """A fresh fixture: `light` started and run for 80 s, its timer not due."""
        self.runtime = fake.Runtime()
        self.addCleanup(self.runtime.close)
        self.assertEqual(self.call(dict(contract_version=3, light=light), 1)[0], 200)
        self.runtime.advance(80)
        return self.runtime.clock().mono

    def accepted(self, light, since):
        return [(e["operation"], e["at"]) for e in self.runtime.capture()["events"]
                if e["light"] == light and e["operation"] != "read" and e["at"] >= since]

    def watching_control(self, runtime):
        """Patch runtime.control_permit so that a keyed Start's attempt to take
        it (the only acquisition with a timeout) is recorded, with whether it was
        "held", and when (on the runtime's current clock) it was finally taken."""
        permit, here, seen, reached = runtime.control_permit, threading.current_thread(), {}, threading.Event()

        class Watched:
            def acquire(self, blocking=True, timeout=-1):
                mine = (blocking and timeout != -1 and threading.current_thread() is not here
                        and not reached.is_set())
                if mine:
                    seen["attempt"] = "free" if permit.acquire(blocking=False) else "held"
                    reached.set()
                    if seen["attempt"] == "free":
                        seen["taken"] = runtime.clock().mono
                        return True
                taken = permit.acquire(blocking, timeout)
                if mine and taken:
                    seen["taken"] = runtime.clock().mono
                return taken

            def release(self):
                permit.release()

            def __enter__(self):
                return self.acquire()

            def __exit__(self, *exc):
                permit.release()

        return patch.object(runtime, "control_permit", Watched()), seen, reached

    def waiting_keyed_start(self, light, counter, seen, reached, replies, playback=SCENE):
        """Start a keyed Start on its own thread and wait for its own attempt to
        take control_permit: it must find it held by the control action."""
        worker = threading.Thread(target=lambda: replies.append(self.call(*self.keyed(light, counter, playback))),
                                  daemon=True)
        worker.start()
        self.assertTrue(reached.wait(5), "the keyed Start never tried to take control_permit")
        self.assertEqual(seen["attempt"], "held")
        return worker

    def final_steps(self, api, entered):
        """Record the clock when a keyed Start reaches its final step's timer
        settlement on `api`."""
        original = api._settle_timer

        def settle(light, at):
            entered.append(api.clock().mono)
            return original(light, at)
        return patch.object(api, "_settle_timer", settle)

    # gate g1028i rounds 20, 25: a reset waits for the keyed Start's look write
    def test_a_reset_waits_for_a_keyed_starts_look_write(self):
        since = self.due_light("strip")
        old_api, adapter = self.runtime.api, self.runtime.registry.get("strip").adapter
        set_power, resets, workers = adapter.set_power, [], []

        def look(on, **kwargs):  # the drain after the 409 sends the expiry look
            if not workers:
                workers.append(threading.Thread(target=lambda: resets.append(self.runtime.handle(
                    request("/__fake/control", dict(action="reset"), counter=None))), daemon=True))
                workers[0].start()
                workers[0].join(0.3)
                self.assertTrue(workers[0].is_alive())  # the reset waits (control_permit)
            return set_power(on, **kwargs)

        with patch.object(adapter, "set_power", look):
            reply = self.call(*self.keyed("strip", 3))
        workers[0].join(5)
        self.assertEqual((reply, resets), (STALE, [(200, {"ok": True})]))
        self.assertEqual([(e.operation, e.at) for e in adapter.events if e.operation != "read"],
                         [("colour", since)])  # the old strip, once
        acquired = []

        def acquire():  # from a second thread
            acquired.append(old_api.lock.acquire(timeout=2))
            if acquired[-1]:
                old_api.lock.release()
        other = threading.Thread(target=acquire, daemon=True)
        other.start()
        other.join(5)
        self.assertEqual(acquired, [True])  # the original lock is free
        new = self.runtime.api
        self.assertIsNot(new, old_api)
        p = new.playbacks["strip"]
        self.assertEqual((p["running"], p["last_end"]), (False, None))  # the new fixture is untouched
        self.assertEqual(self.accepted("strip", 0), [])

    # gate g1028i rounds 21, 25 (finding 4, and the LOW): a keyed Start that
    # waits across a reset finishes on the fixture it entered, in its clock
    def test_a_keyed_start_waiting_across_a_reset_finishes_on_its_own_fixture(self):
        since = self.due_light("strip")
        old_api, old_strip = self.runtime.api, self.runtime.registry.get("strip").adapter
        published, go, resets, replies, settled = threading.Event(), threading.Event(), [], [], []
        library = fake.FakeLibrary

        def paused_library(*args, **kwargs):  # reset has published its registry, not its API
            published.set()
            go.wait(10)
            return library(*args, **kwargs)

        watching, seen, reached = self.watching_control(self.runtime)
        with watching, patch.object(fake, "FakeLibrary", paused_library), self.final_steps(old_api, settled):
            resetting = threading.Thread(target=lambda: resets.append(self.runtime.handle(
                request("/__fake/control", dict(action="reset"), counter=None))), daemon=True)
            resetting.start()
            try:
                self.assertTrue(published.wait(5))
                worker = self.waiting_keyed_start("strip", 3, seen, reached, replies)
                self.assertEqual(settled, [])  # its final step waits for the reset
            finally:
                go.set()
                resetting.join(5)
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(resets, [(200, {"ok": True})])
        # It entered the old API at receipt and finished there, at its own clock.
        self.assertEqual((replies, settled), ([STALE], [since]))
        self.assertEqual(old_api.playbacks["strip"]["last_end"]["reason"], "timer")
        # Its counter is consumed there; never a 400 that leaves it reusable.
        self.assertEqual(old_api.handle(request("/api/start", self.keyed("strip", 3)[0], counter=3)), STALE)
        self.assertEqual([e.operation for e in old_strip.events if e.operation != "read"], [])
        self.assertEqual(self.accepted("strip", 0), [])  # the new fixture is untouched

    # gate g1028i round 25, finding 5: the fault of the fixture that runs it
    def test_a_keyed_start_reads_the_deadline_fault_of_its_own_fixture(self):
        self.running_light("strip")
        self.assertEqual(self.runtime.handle(request("/__fake/control", dict(
            action="fault", light="strip", kind="deadline-exceeded"), counter=None)), (200, {"ok": True}))
        old_api, runtime, replies = self.runtime.api, self.runtime, []
        published, go, workers = threading.Event(), threading.Event(), []
        iterate = fake.LightRegistry.__iter__

        def paused_iter(registry):  # reset has published its new API, not yet its faults
            if (runtime.api is not old_api and not published.is_set()
                    and threading.current_thread() is not threading.main_thread()):
                published.set()
                go.wait(10)
            return iterate(registry)

        watching, seen, reached = self.watching_control(runtime)
        with watching, patch.object(fake.LightRegistry, "__iter__", paused_iter):
            resetting = threading.Thread(target=lambda: runtime.handle(
                request("/__fake/control", dict(action="reset"), counter=None)), daemon=True)
            resetting.start()
            try:
                self.assertTrue(published.wait(5))
                self.assertIn("deadline-exceeded", runtime.faults.get("strip", set()))  # the old faults
                workers.append(self.waiting_keyed_start("strip", 3, seen, reached, replies, playback=STOPPED))
            finally:
                go.set()
                resetting.join(5)
            workers[0].join(5)
        # On the new fixture, stopped and without the fault: accepted.
        self.assertEqual(replies[0][0], 200)
        self.assertTrue(runtime.api.playbacks["strip"]["running"])

    # gate g1028i round 25, finding 2: one deadline from receipt through both waits
    def test_a_keyed_start_spends_one_deadline_across_its_controller_and_control_waits(self):
        self.running_light("strip")
        runtime = self.runtime
        owner = runtime.registry.get("strip").config.adapter.credential_owner
        controller, control = runtime.api.controller_permits[owner], runtime.control_permit
        held, release_controller, release_control = threading.Event(), threading.Event(), threading.Event()

        def busy():  # the controller for 2 s, a control action for 4 s (real time)
            self.assertTrue(controller.acquire(timeout=5))
            with control:
                held.set()
                release_controller.wait(2)
                controller.release()
                release_control.wait(2)
        holder = threading.Thread(target=busy, daemon=True)
        holder.start()
        self.assertTrue(held.wait(5))
        try:
            started = time.monotonic()
            reply = self.call(*self.keyed("strip", 3, expect(True, "scene", "rainbow")))
            elapsed = time.monotonic() - started
        finally:
            release_controller.set()
            release_control.set()
            holder.join(5)
        self.assertEqual(reply, (503, {"error": "deadline-exceeded"}))
        self.assertLess(elapsed, 3.5)  # within its 3 s budget, never a fresh one after the controller

    # gate g1028i round 25, finding 3: the Start keeps its receipt time
    def test_a_keyed_start_waiting_for_an_advance_keeps_its_request_time(self):
        outcomes = []
        for keyed in (False, True):
            with self.subTest(keyed=keyed):
                self.runtime = fake.Runtime()
                self.addCleanup(self.runtime.close)
                runtime, advancing, workers, replies = self.runtime, threading.current_thread(), [], []
                watching, seen, reached = self.watching_control(runtime)
                step, fired = runtime.clock.advance, []

                def first_step(seconds):  # the advance holds control_permit; the clock has not moved
                    if not fired and threading.current_thread() is advancing:
                        fired.append(runtime.clock().mono)
                        if keyed:
                            workers.append(self.waiting_keyed_start("strip", 1, seen, reached, replies,
                                                                    playback=STOPPED))
                        else:
                            workers.append(threading.Thread(target=lambda: replies.append(self.call(
                                dict(contract_version=3, light="strip"), 1)), daemon=True))
                            workers[0].start()
                            workers[0].join(5)
                    return step(seconds)

                with watching, patch.object(runtime.clock, "advance", first_step):
                    self.assertEqual(runtime.handle(request("/__fake/control", dict(action="advance", seconds=2),
                                                            counter=None)), (200, {"ok": True}))
                    workers[0].join(5)
                code, body = replies[0]
                self.assertEqual(code, 200)
                strip = next(light for light in body["lights"] if light["id"] == "strip")["playback"]
                outcomes.append((fired[0], body["server_time"], strip["started_at"], runtime.api.phase_at["strip"]))
        self.assertEqual(outcomes[1], outcomes[0])  # request entry, as for an ordinary Start

    # gate g1028i round 25, finding 1: an ordinary POST leaves a queued A13 look
    def test_an_ordinary_post_never_takes_a_queued_a13_look(self):
        for light in ("strip", "panels", "pendant"):
            with self.subTest(light=light):
                since = self.due_light(light)
                with drain_while_the_lock_is_held(self, self.runtime):
                    self.assertEqual(self.call(*self.keyed(light, 3)), STALE)
                self.assertIn("timer_look", self.runtime.api.intents[light])
                other = "panels" if light == "strip" else "strip"  # an ordinary POST: its drain visits every light
                self.assertEqual(self.call(dict(contract_version=3, light=other, round=61), 4,
                                           path="/api/settings")[0], 200)
                self.assertIn("timer_look", self.runtime.api.intents[light])  # its drain left it
                self.assertEqual(self.runtime.handle(request("/__fake/control", dict(action="advance", seconds=600),
                                                             counter=None)), (200, {"ok": True}))
                self.assertEqual(self.accepted(light, since), [("colour", since + 1)])

    # gate g1028i round 24, finding 1
    def test_a_second_keyed_start_never_cancels_the_first_ones_queued_look(self):
        # Two keyed Starts while the light is running and due: the first ends
        # the timer (409) and its look stays queued (the drain finds the light
        # busy: a reader holds api.lock); the second finds no due timer (409)
        # and must leave that look. A single 600 s advance sends it at 81.
        for light in ("strip", "panels", "pendant"):
            with self.subTest(light=light):
                since = self.due_light(light)
                with drain_while_the_lock_is_held(self, self.runtime):
                    first = self.call(*self.keyed(light, 3))
                self.assertIn("timer_look", self.runtime.api.intents[light])
                with drain_while_the_lock_is_held(self, self.runtime):
                    second = self.call(*self.keyed(light, 4))
                self.assertEqual((first, second), (STALE, STALE))
                self.assertIn("timer_look", self.runtime.api.intents[light])  # still queued
                self.assertEqual(self.runtime.handle(request("/__fake/control", dict(action="advance", seconds=600),
                                                             counter=None)), (200, {"ok": True}))
                self.assertEqual(self.accepted(light, since), [("colour", since + 1)])

    def advance_with_a_keyed_start(self, light, *, at, before=lambda: None, keyed=True, due=True):
        """A single 600 s advance; at hook point `at` it runs `before` and, if
        `keyed`, a keyed Start on its own thread, whose final step waits for the
        advance. Returns the advance reply, the keyed replies, the light's state
        and its accepted writes."""
        since = self.due_light(light) if due else self.running_light(light)
        runtime, api, advancing = self.runtime, self.runtime.api, threading.current_thread()
        replies, workers, fired, done = [], [], [], []
        watching, seen, reached = self.watching_control(runtime)

        def hook():
            if fired or threading.current_thread() is not advancing:
                return
            fired.append(True)
            before()
            if keyed:
                workers.append(self.waiting_keyed_start(light, 3, seen, reached, replies))

        hooks = ExitStack()
        if at == "first clock step":
            step = runtime.clock.advance
            hooks.enter_context(patch.object(runtime.clock, "advance", lambda seconds: (hook(), step(seconds))[1]))
        elif at == "playback read":
            last, state = list(runtime.registry)[-1].adapter, dict(armed=False)
            snapshot = last.snapshot

            def armed(*args, **kwargs):  # the advance's last idle check
                result = snapshot(*args, **kwargs)
                state["armed"] = threading.current_thread() is advancing
                return result

            class ApiSeenByTheAdvance:  # its next playback read is the hook
                def __getattr__(self, name):
                    if name == "playbacks" and state["armed"]:
                        state["armed"] = False
                        hook()
                    return getattr(api, name)
            hooks.enter_context(patch.object(last, "snapshot", armed))
            hooks.enter_context(patch.object(runtime, "api", ApiSeenByTheAdvance()))
        else:  # "timer scan": the scan reads the clock for each running timer
            clock, calls = runtime.clock, []

            class ClockSeenByTheAdvance:
                def __call__(self):
                    if threading.current_thread() is advancing:
                        calls.append(True)
                        if len(calls) == 2:
                            hook()
                    return clock()

                def __getattr__(self, name):
                    return getattr(clock, name)
            hooks.enter_context(patch.object(runtime, "clock", ClockSeenByTheAdvance()))
        with watching:
            with hooks:
                advanced = runtime.handle(request("/__fake/control", dict(action="advance", seconds=600),
                                                  counter=None))
                done.append(runtime.clock().mono)
            for worker in workers:
                worker.join(5)
                self.assertFalse(worker.is_alive())
        self.assertEqual(fired, [True])
        if keyed:
            self.assertGreaterEqual(seen["taken"], done[0])  # its control wait ended after the advance
        p = api.playbacks[light]
        return advanced, replies, (p["running"], (p["last_end"] or {}).get("reason")), self.accepted(light, since)

    # gate g1028i rounds 23 and 24 (findings 2-4): a keyed Start never overlaps an advance
    def test_a_keyed_start_during_an_advance_waits_and_the_outcome_is_the_advances(self):
        other = "fedcba9876543210"
        for light in ("strip", "panels", "pendant"):
            def shorten():  # r24 #2: due after the skip decision, before the clock moves
                self.assertEqual(self.runtime.handle(request("/api/settings", dict(
                    contract_version=3, light=light, duration=1), counter=9, client=other))[0], 200)

            def favourite():  # r24 #3: a library commit replaces api.intents
                prefs = self.runtime.api._playback(light, self.runtime.clock())
                chosen = next(str(i) for i in range(1, 7) if str(i) != prefs["chosen"])
                self.assertEqual(self.runtime.handle(request("/api/chosen", dict(
                    contract_version=3, light=light, chosen=chosen), counter=9, client=other))[0], 200)

            cases = (("before the playback read", "playback read", lambda: None, True),  # r23 #1
                     ("due after the skip decision", "first clock step", shorten, False),  # r24 #2
                     ("after a favourite change", "first clock step", favourite, True),  # r24 #3
                     ("inside the timer scan", "timer scan", lambda: None, True))  # r24 #4
            for name, at, before, due in cases:
                with self.subTest(light=light, case=name):
                    advanced, replies, state, writes = self.advance_with_a_keyed_start(
                        light, at=at, before=before, due=due)
                    twin = self.advance_with_a_keyed_start(light, at=at, before=before, due=due, keyed=False)
                    self.assertEqual(advanced, (200, {"ok": True}))  # never 400
                    # It waited past its deadline (the advance moved the clock 600 s):
                    # the refusal an expired request gets, after its first comparison.
                    self.assertEqual(replies, [(503, {"error": "deadline-exceeded"})])
                    self.assertEqual((advanced, state, writes), (twin[0], twin[2], twin[3]))  # as without it
                    self.assertEqual(state, (False, "timer"))
                    if due:  # due before the advance: one look at its first tick
                        self.assertEqual(writes, [("colour", 81)])

    # gate g1028i round 23, finding 2 (round 25: the advance waits for the drain)
    def test_an_advance_waits_for_a_keyed_starts_look_dispatch(self):
        for light in ("strip", "panels", "pendant"):
            with self.subTest(light=light):
                since = self.due_light(light)
                runtime, api = self.runtime, self.runtime.api
                preflight, started, workers, results = api.preflight, threading.Event(), [], []

                def paused_preflight(lid, **kwargs):
                    if kwargs.get("stop") and lid == light and not started.is_set():
                        started.set()  # the look is dequeued: an advance tries to run
                        workers.append(threading.Thread(target=lambda: results.append(runtime.handle(request(
                            "/__fake/control", dict(action="advance", seconds=600), counter=None))), daemon=True))
                        workers[0].start()
                        workers[0].join(0.3)
                        self.assertTrue(workers[0].is_alive())
                        self.assertEqual(runtime.clock().mono, since)  # the clock has not moved
                    return preflight(lid, **kwargs)

                with patch.object(api, "preflight", paused_preflight):
                    reply = self.call(*self.keyed(light, 3))
                workers[0].join(5)
                self.assertEqual((reply, results), (STALE, [(200, {"ok": True})]))
                self.assertEqual(self.accepted(light, since), [("colour", since)])  # once, by its drain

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

    def injected(self, stream):
        """A Hue adapter whose bridge was given `stream` (HueBridge(stream=...))."""
        model = hue_stream.ClipModel()
        bridge = hue_stream.HueBridge(model, clock=model.clock, wait=model.clock.advance, stream=stream)
        adapter = hue_stream.HueAdapter(hue_stream.AdapterConfig("area", "hue", credential_owner="reference"),
                                        bridge=bridge, binding=model.binding)
        hue_stream.call(adapter, "refresh", "health")
        hue_stream.call(adapter, "refresh", "layout")
        self.addCleanup(bridge.close)
        return adapter


if __name__ == "__main__":
    unittest.main()
