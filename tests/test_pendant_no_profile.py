"""OPS-941 gate regressions using isolated MQTT, clocks and private fake stores."""

import json
import math
import os
from copy import deepcopy
from dataclasses import replace
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

from service import api_v3, layout_overlay
from service.adapters.base import ColourFrame, DispatchContext, PlaySettings, Sample
from test_adapter_pendant import Fixture, Receipt
import test_v3_runtime_convergence as convergence


def _off_report_dispatch_probe():
    """Run probe f in a child so a regression cannot deadlock test cleanup."""
    case = unittest.TestCase()
    f = Fixture(case, recovery_profile=False).ready()
    case.assertIsNone(f.call("apply_step", PlaySettings(), 0).error)
    case.assertTrue(f.adapter._owned)
    f.clock.advance(1)
    in_lane, holds_lock = threading.Event(), threading.Event()
    real_clock = f.adapter.clock
    hooked, checks, done, errors = [], [], {}, []

    def clock():
        if threading.current_thread().name == "paho" and not hooked:
            hooked.append(True)
            holds_lock.set()
            case.assertTrue(in_lane.wait(2), "dispatch did not reach its lane check")
        return real_clock()

    def is_current():
        checks.append(True)
        if len(checks) == 2:
            in_lane.set()
            case.assertTrue(holds_lock.wait(2), "OFF report did not acquire its lock")
            f.adapter.truth()
        return True

    def controller():
        try:
            done["controller"] = f.adapter.apply_step(PlaySettings(), .1,
                context=DispatchContext.from_receipt(real_clock(), is_current))
        except Exception as error:
            errors.append(error)

    def paho():
        try:
            f.client.message(f.binding.topics[0], dict(state="OFF", brightness=94,
                color_mode="color_temp", color_temp=370))
            done["paho"] = True
        except Exception as error:
            errors.append(error)

    f.adapter.clock = clock
    threads = [threading.Thread(target=controller, name="controller", daemon=True),
               threading.Thread(target=paho, name="paho", daemon=True)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(3)
    alive = any(thread.is_alive() for thread in threads)
    if not alive:
        case.doCleanups()
    case.assertFalse(alive, "lock-order deadlock (_lock -> _lane vs _lane -> _lock)")
    case.assertEqual(errors, [])
    case.assertEqual(set(done), {"controller", "paho"})
    case.assertTrue(hooked)
    case.assertEqual(f.foreign, 1)


class PendantOffReportConcurrency(unittest.TestCase):
    def test_probe_f_owned_off_report_vs_dispatch_lane(self):
        # Bounded joins inside the child prove both paths completed; the outer
        # deadline also bounds unexpected stalls before the joins are reached.
        result = subprocess.run([sys.executable, "-c",
            f"import sys; sys.path.insert(0, {os.path.dirname(os.path.abspath(__file__))!r}); "
            "from test_pendant_no_profile import _off_report_dispatch_probe; "
            "_off_report_dispatch_probe()"], capture_output=True, text=True, timeout=12)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_foreign_notifications_release_adapter_and_lane_locks(self):
        for profile, event in ((False, "set"), (False, "off-report"),
                               (False, "state-report"), (True, "set"), (True, "off-report")):
            with self.subTest(profile=profile, event=event):
                f = Fixture(self, recovery_profile=profile).ready()
                seen = []
                def notified(kind):
                    seen.append((kind, f.adapter._lock._is_owned(), f.adapter._lane._is_owned()))
                f.adapter.set_on_foreign(lambda: notified("foreign"))
                f.adapter.set_on_foreign_summary(lambda summary: notified("summary"))
                if event != "state-report":
                    self.assertIsNone(f.call("apply_step", PlaySettings(), 0).error)
                if event == "set":
                    f.client.message(f.binding.topics[0] + "/set", dict(state="OFF"))
                else:
                    f.observation("up", on=False)
                expected = (["summary"] if event == "state-report" else
                            ["foreign"] if profile and event == "off-report" else
                            ["summary", "foreign"])
                self.assertEqual(seen, [(kind, False, False) for kind in expected])

    def test_rejected_client_disconnect_callbacks_release_adapter_and_lane_locks(self):
        for profile in (False, True):
            for rejection in ("stale", "tainted", "closed"):
                for callback in ("_on_socket_open", "_on_connect"):
                    with self.subTest(profile=profile, rejection=rejection, callback=callback):
                        f = Fixture(self, recovery_profile=profile).ready()
                        client = f.mqtt.Client() if rejection == "stale" else f.client
                        if rejection == "tainted":
                            f.adapter._tainted = True
                        elif rejection == "closed":
                            f.adapter._closed = True
                        seen = []
                        disconnect = client.disconnect
                        def disconnected():
                            seen.append((f.adapter._lock._is_owned(), f.adapter._lane._is_owned()))
                            if len(seen) == 1:
                                f.adapter._on_disconnect(client, None)
                            disconnect()
                        with patch.object(client, "disconnect", disconnected):
                            if callback == "_on_socket_open":
                                f.adapter._on_socket_open(client, None, client.socket())
                            else:
                                f.adapter._on_connect(client, None, None, 0, None)
                        self.assertTrue(seen)
                        self.assertTrue(all(held == (False, False) for held in seen), seen)


class NoProfilePendant(unittest.TestCase):
    setUp = convergence.RuntimeConvergence.setUp
    runtime = convergence.RuntimeConvergence.runtime
    post = convergence.RuntimeConvergence.post
    pendant_runtime = convergence.RuntimeConvergence.pendant_runtime
    paint_no_profile_frames = convergence.RuntimeConvergence.paint_no_profile_frames

    def playing(self):
        if getattr(self, "active_runtime", None) is not None:
            self.active_runtime.close()
        runtime, adapter, mqtt = self.pendant_runtime(recovery_profile=False)
        self.active_runtime = runtime
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        client = mqtt.clients[-1]
        self.paint_no_profile_frames(runtime, adapter, client, 3)
        return runtime, adapter, client

    def command(self, adapter, client, value, lamp=0, suffix=""):
        client.message(adapter._binding.topics[lamp] + "/set" + suffix, value)

    def report(self, adapter, client, state, lamp=0):
        client.message(adapter._binding.topics[lamp], dict(state=state, brightness=94,
            color_mode="color_temp", color_temp=370))

    def stopped_idle(self):
        runtime, adapter, client = self.playing()
        self.assertEqual(self.post(runtime, "/api/stop", look="off")[0], 200)
        runtime.paint("pendant")
        runtime.process_events()
        self.assertFalse(runtime.api.status()["running"])
        self.assertFalse(adapter._owned)
        self.clock.advance(5)  # outside the service's own-OFF echo window
        return runtime, adapter, client

    def try_frames(self, runtime, client, count):
        # Reuse the gate's P1/Q1/Q3/R1 timing, including Q1's long retry window.
        before = len(client.calls)
        for _ in range(count):
            due = runtime.next_frame.get("pendant", self.clock().mono)
            self.clock.advance(max(1, due - self.clock().mono))
            runtime.paint("pendant")
            runtime.process_events()
        sent = [call for call in client.calls[before:] if call[0].endswith("/set")]
        self.assertTrue(runtime.api.status()["running"])
        self.assertTrue(sent, "controller running, no frame admitted")
        return sent

    def test_idle_commands_then_start_resume_frames(self):
        # P1, Q1 and Q3: idle ON, OFF and opaque /set/brightness, both lamps.
        for value, suffix, paints in ((dict(state="ON"), "", 5),
                                      (dict(state="OFF"), "", 120),
                                      (dict(brightness=10), "/brightness", 10)):
            for lamp in (0, 1):
                with self.subTest(value=value, suffix=suffix, lamp=lamp):
                    runtime, adapter, client = self.stopped_idle()
                    before = len(client.calls)
                    self.command(adapter, client, value, lamp, suffix)
                    runtime.process_events()
                    self.assertIsNone(runtime.pendant_foreign)
                    self.assertEqual(len(client.calls), before)
                    self.clock.advance(5)
                    self.assertEqual(self.post(runtime, "/api/start")[0], 200)
                    self.try_frames(runtime, client, paints)
                    self.assertFalse(adapter._foreign_frame_pending)
                    self.paint_no_profile_frames(runtime, adapter, client, 3)

    def test_idle_set_then_house_start_resumes_frames(self):
        for lamp in (0, 1):
            with self.subTest(lamp=lamp):
                runtime, adapter, client = self.stopped_idle()
                self.assertEqual(self.post(runtime, "/api/lights/participation",
                                           light="pendant", enabled=True)[0], 200)
                self.command(adapter, client, dict(state="ON"), lamp)
                runtime.process_events()
                self.assertFalse(adapter._foreign_frame_pending)
                self.clock.advance(5)
                program = runtime.api.playbacks["pendant"]["settings"]["program"]
                self.assertEqual(self.post(runtime, "/api/house/start", program=program)[0], 200)
                self.assertTrue(runtime.api.house._owned("pendant"))
                self.try_frames(runtime, client, 20)
                self.assertFalse(adapter._foreign_frame_pending)
                self.paint_no_profile_frames(runtime, adapter, client, 3)

    def test_set_inside_begin_after_clear_frame_resumes_frames(self):
        # R1: old-epoch /set after clear_frame, before begin increments run_epochs.
        for idle in (False, True):
            for lamp in (0, 1):
                with self.subTest(idle=idle, lamp=lamp):
                    runtime, adapter, client = self.stopped_idle() if idle else self.playing()
                    self.clock.advance(2)
                    clear, injected = adapter.clear_frame, []
                    epoch = runtime.api.run_epochs["pendant"]
                    last_end = deepcopy(runtime.api.status()["last_end"])

                    def clear_then_set(**kwargs):
                        result = clear(**kwargs)
                        if not injected:
                            injected.append(True)
                            self.assertEqual(runtime.api.run_epochs["pendant"], epoch)
                            self.command(adapter, client, dict(state="ON"), lamp)
                        return result

                    with patch.object(adapter, "clear_frame", clear_then_set):
                        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
                    self.assertEqual(injected, [True])
                    self.assertGreater(runtime.api.run_epochs["pendant"], epoch)
                    runtime.process_events()
                    self.try_frames(runtime, client, 30)
                    self.assertEqual(runtime.api.status()["last_end"], last_end)
                    self.assertFalse(adapter._foreign_frame_pending)
                    self.paint_no_profile_frames(runtime, adapter, client, 3)

    def test_acknowledgement_does_not_clear_a_newer_owned_detection(self):
        f = Fixture(self, recovery_profile=False).ready()
        summaries = []
        f.adapter.set_on_foreign_summary(summaries.append)
        self.assertIsNone(f.call("apply_step", PlaySettings(), 0).error)
        self.command(f.adapter, f.client, dict(state="ON"))
        self.command(f.adapter, f.client, dict(state="OFF"), lamp=1)
        first, second = (summary.detection_sequence for summary in summaries)
        self.assertGreater(second, first)
        self.assertEqual(f.adapter._foreign_frame_pending, second)
        f.adapter.acknowledge_foreign_detection(first)
        f.adapter.acknowledge_foreign_detection(0)  # a passive report has no detection
        self.assertEqual(f.adapter._foreign_frame_pending, second)
        for cancel in (False, True):
            f.adapter.frame_handoff(cancel=cancel)
            self.assertEqual(f.adapter._foreign_frame_pending, second)
            self.assertEqual(f.call("apply_step", PlaySettings(), 0).error, "deadline-exceeded")
        before = len(f.client.calls)
        f.adapter.acknowledge_foreign_detection(second)
        self.assertFalse(f.adapter._foreign_frame_pending)
        f.clock.advance(2)  # retain the adapter's ordinary animation floor
        self.assertIsNone(f.call("apply_step", PlaySettings(), 0).error)
        self.assertEqual(len(f.client.calls), before + 2)

    def test_controller_acknowledges_idle_and_owned_detections(self):
        for idle in (False, True):
            with self.subTest(idle=idle):
                runtime, adapter, client = self.stopped_idle() if idle else self.playing()
                self.command(adapter, client, dict(state="ON"))
                self.assertEqual(bool(adapter._foreign_frame_pending), not idle)
                with patch.object(adapter, "acknowledge_foreign_detection",
                                  wraps=adapter.acknowledge_foreign_detection) as acknowledged:
                    runtime.process_events()
                acknowledged.assert_called_once_with(adapter._foreign_sequence)
                self.assertFalse(adapter._foreign_frame_pending)
                self.assertFalse(runtime.api.status()["running"])

    def off_report_before_frame_admission(self, *, replacement, brightness=False):
        for lamp in (0, 1):
            with self.subTest(lamp=lamp):
                runtime, adapter, client = self.playing()
                self.clock.advance(1.5)
                self.clock.advance(max(0, runtime.next_frame["pendant"] - self.clock().mono))
                if replacement:
                    settings = runtime.api.playbacks["pendant"]["settings"]
                    settings["offset"] = 60 if settings["offset"] != 60 else 61
                if brightness:
                    generation = runtime.api.generations["pendant"]
                    self.assertEqual(self.post(runtime, "/api/settings", brightness=60)[0], 200)
                    self.assertEqual(runtime.api.generations["pendant"], generation)
                before, generation = len(client.calls), adapter.snapshot().generation
                lamps = ["ON", "ON"]
                run, drain = adapter._run, runtime.process_events
                drains, injected = [], []

                def process_events():
                    drain()
                    drains.append(True)

                def admit(context, action, **kwargs):
                    if kwargs.get("output") and not kwargs.get("look") and not injected:
                        # Both paint drains have finished, but _run has yet to
                        # capture its generation or acquire the output lane.
                        self.assertEqual(len(drains), 2)
                        self.assertTrue(runtime.api.playbacks["pendant"]["running"])
                        self.assertTrue(adapter._owned)
                        self.assertEqual(adapter.snapshot().generation, generation + int(replacement))
                        self.assertEqual(len(client.calls), before)
                        injected.append(True)
                        lamps[lamp] = "OFF"
                        self.report(adapter, client, "OFF", lamp)
                    return run(context, action, **kwargs)

                publish = client.publish
                def published(topic, payload, **kwargs):
                    value = json.loads(payload)
                    if "state" in value:
                        lamps[adapter._binding.topics.index(topic[:-4])] = value["state"]
                    return publish(topic, payload, **kwargs)

                with patch.object(runtime, "process_events", process_events), \
                        patch.object(adapter, "_run", admit), patch.object(client, "publish", published):
                    runtime.paint("pendant")
                self.assertEqual(injected, [True])
                runtime.process_events()
                status = runtime.api.status()
                self.assertFalse(status["running"])
                ended = status["last_end"]
                self.assertEqual((ended["reason"], ended["look"]), ("foreign", "none"))
                self.assertEqual(lamps[lamp], "OFF")
                self.assertEqual(client.calls[before:], [])  # no ON escaped; no correction needed
                for _ in range(3):
                    self.clock.advance(2)
                    runtime.paint("pendant")
                    runtime.process_events()
                self.assertEqual(client.calls[before:], [])
                self.assertEqual(runtime.api.status()["last_end"], ended)
                self.assertEqual(self.post(runtime, "/api/start")[0], 200)
                self.paint_no_profile_frames(runtime, adapter, client, 1)

    def test_off_report_before_replacement_frame_admission(self):
        self.off_report_before_frame_admission(replacement=True)

    def test_off_report_before_ordinary_frame_admission(self):
        self.off_report_before_frame_admission(replacement=False)

    def test_off_report_before_live_brightness_frame_admission(self):
        self.off_report_before_frame_admission(replacement=False, brightness=True)

    def test_pending_off_detection_fences_frames_before_notification_returns(self):
        for method in ("apply_step", "apply_colours"):
            for cancel in (False, True):
                with self.subTest(method=method, cancel_handoff=cancel):
                    f = Fixture(self, recovery_profile=False).ready()
                    args = ((PlaySettings(), 0) if method == "apply_step" else
                            (ColourFrame(0, PlaySettings(), (Sample("up", dict(ct=370)),
                                                            Sample("down", dict(ct=370)))),))
                    self.assertIsNone(f.call(method, *args).error)
                    f.clock.advance(1.5)
                    before, results = len(f.client.calls), []

                    def notified(summary):
                        # Reenter before the controller receives the detection.
                        # A continuing handoff must preserve the admission fence
                        # even when it increments the adapter generation again.
                        f.adapter.frame_handoff(cancel=cancel)
                        results.append(f.call(method, *args))

                    f.adapter.set_on_foreign_summary(notified)
                    f.observation("up", on=False)
                    self.assertEqual(len(results), 1)
                    self.assertEqual(results[0].error, "deadline-exceeded")
                    self.assertEqual(len(f.client.calls), before)
                    self.assertEqual(f.foreign, 1)
                    f.adapter.cancel()  # a new explicit run may acquire output
                    self.assertIsNone(f.call(method, *args, start=True).error)
                    self.assertEqual(len(f.client.calls), before + 2)

    def test_paint_settings_recheck_ignores_cancel_error(self):
        for profile in (False, True):
            for handoff in (False, True):
                with self.subTest(profile=profile, handoff=handoff):
                    runtime, adapter, mqtt = self.pendant_runtime(recovery_profile=profile)
                    try:
                        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
                        self.clock.advance(1)
                        runtime.paint("pendant")
                        self.assertTrue(runtime.api.playbacks["pendant"]["running"])
                        before = len(mqtt.clients[-1].calls)
                        generation = runtime.api.generations["pendant"]
                        settings = runtime.api.playbacks["pendant"]["settings"]
                        # A12 brightness stays in the same generation. Offset
                        # retains this cancellation-error replan regression.
                        settings["offset"] = 60 if settings["offset"] != 60 else 61
                        cancelled = adapter.cancel

                        def cancel_error(**kwargs):
                            return replace(cancelled(**kwargs), error="internal")

                        self.clock.advance(1)
                        with patch.object(adapter, "frame_handoff", adapter.frame_handoff if handoff else None), \
                                patch.object(adapter, "cancel", side_effect=cancel_error) as cancel:
                            runtime.paint("pendant")
                        cancel.assert_called_once()
                        self.assertEqual(runtime.api.generations["pendant"], generation + 1)
                        self.assertEqual(runtime.engine["pendant"]["generation"], generation + 1)
                        self.assertEqual(runtime.engine["pendant"]["settings"], settings)
                        self.assertTrue(runtime.api.playbacks["pendant"]["running"])
                        self.assertGreater(len(mqtt.clients[-1].calls), before)
                    finally:
                        runtime.close()

    def test_off_report_between_replan_cancel_and_replacement_frame(self):
        for change in ("settings", "layout", "layout-post", "house"):
            for lamp in (0, 1):
                with self.subTest(change=change, lamp=lamp):
                    runtime, adapter, client = self.playing()
                    if change == "house":
                        self.assertEqual(self.post(runtime, "/api/lights/participation",
                                                   light="pendant", enabled=True)[0], 200)
                        self.assertEqual(self.post(runtime, "/api/house/start", program="rainbow")[0], 200)
                        self.clock.advance(1)
                        runtime.paint("pendant")
                    self.clock.advance(1.5)
                    self.assertTrue(adapter._owned)
                    before = len(client.calls)
                    cancelled, injected = adapter.cancel, []

                    def cancel_then_report(**kwargs):
                        result = cancelled(**kwargs)
                        if not injected:
                            injected.append(adapter.snapshot().generation)
                            self.assertTrue(runtime.api.playbacks["pendant"]["running"])
                            self.assertIsNone(adapter.pendant_snapshot()["sent"])
                            self.assertEqual(len(client.calls), before)
                            # Exactly the gap: the old lane has been cancelled,
                            # and no replacement has entered MQTT. Only a report,
                            # never a /set or a controller-side foreign call.
                            self.report(adapter, client, "OFF", lamp)
                        return result

                    if change == "layout-post":
                        self.assertIsNone(adapter.refresh("layout", context=DispatchContext(
                            self.clock().mono + 3, lambda: True)).error)
                    layout = adapter.read_layout(at=self.clock())
                    changed_layout = replace(layout, revision="f" * 64)
                    with patch.object(adapter, "cancel", cancel_then_report):
                        if change == "settings":
                            # Exercise paint's revalidation of changed settings;
                            # Non-brightness HTTP settings normally queue a new generation.
                            settings = runtime.api.playbacks["pendant"]["settings"]
                            settings["offset"] = 60 if settings["offset"] != 60 else 61
                        elif change == "house":
                            self.assertTrue(runtime.api.house.replan("pendant"))
                        elif change == "layout-post":
                            self.assertFalse(runtime.api.house._owned("pendant"))
                            value = dict(light="pendant", base_revision=layout.revision, reset=True)
                            self.assertEqual(self.post(runtime, "/api/lights/layout", **value),
                                             (400, dict(error="unsupported")))
                            # Public placement edits are Hue-only. Supply an
                            # accepted layout-stage fake to cover this route's
                            # continuation without changing that contract guard.
                            def stage(body, *, config, library_revision, device, overlay=None):
                                self.assertEqual(body["light"], "pendant")
                                self.assertTrue(body["reset"])
                                self.assertEqual(body["base_revision"], layout.revision)
                                self.assertEqual(device.revision, layout.revision)
                                self.assertIsNone(overlay)
                                return layout_overlay.OverlayEdit(library_revision, layout.revision,
                                    "pendant", None, layout)

                            with patch.object(api_v3, "stage_layout_write", side_effect=stage), \
                                    patch.object(layout_overlay, "stage_layout_write", side_effect=stage):
                                self.assertEqual(self.post(runtime, "/api/lights/layout", **value)[0], 200)
                        with patch.object(adapter, "read_layout", return_value=(
                                changed_layout if change == "layout" else layout)):
                            runtime.paint("pendant")
                    self.assertEqual(len(injected), 1)
                    runtime.process_events()
                    status = runtime.api.status()
                    self.assertFalse(status["running"])
                    ended = status["last_end"]
                    self.assertEqual((ended["reason"], ended["look"]), ("foreign", "none"))
                    self.assertIsNone(status["now"]["sent"])
                    self.assertFalse(adapter._owned)
                    self.assertIsNone(adapter.snapshot().quarantine)
                    # No in-flight write existed, so a report alone needs no M1.
                    self.assertEqual(client.calls[before:], [])
                    for state in ("OFF", "ON", "OFF"):
                        self.report(adapter, client, state, lamp)
                        self.clock.advance(2)
                        runtime.paint("pendant")
                        runtime.process_events()
                    self.assertEqual(client.calls[before:], [])
                    self.assertEqual(runtime.api.status()["last_end"], ended)

    def test_off_report_between_recipe_frame_clear_and_replacement(self):
        for house in (False, True):
            with self.subTest(house=house):
                runtime, adapter, client = self.playing()
                if house:
                    self.assertEqual(self.post(runtime, "/api/lights/participation",
                                               light="pendant", enabled=True)[0], 200)
                    self.assertEqual(self.post(runtime, "/api/house/start", program="rainbow")[0], 200)
                    self.clock.advance(1)
                    runtime.paint("pendant")
                self.clock.advance(1.5)
                before, injected = len(client.calls), []
                clear = adapter.clear_frame

                def clear_then_report(**kwargs):
                    result = clear(**kwargs)
                    if not injected:
                        injected.append(True)
                        self.assertTrue(runtime.api.playbacks["pendant"]["running"])
                        self.assertIsNone(adapter.pendant_snapshot()["sent"])
                        self.assertEqual(len(client.calls), before)
                        self.report(adapter, client, "OFF")
                    return result

                program = runtime.api.playbacks["pendant"]["settings"]["program"]
                recipe = runtime.api.recipe("pendant", program)
                scene = dict(name="Example", **{k: deepcopy(recipe[k]) for k in (
                    "kind", "colours", "tempo", "bri", "transition", "plays", "direction")})
                colour = scene["colours"][0]
                key, value = ("ct", 250) if "ct" in colour else ("hue", 15)
                colour[key] = value if colour[key] != value else value + 1
                with patch.object(adapter, "clear_frame", clear_then_report):
                    self.assertEqual(self.post(runtime, "/api/scenes/override", id=program,
                        scene=scene, expect=runtime.api._view()["library_revision"])[0], 200)
                    runtime.paint("pendant")
                self.assertEqual(injected, [True])
                runtime.process_events()
                status = runtime.api.status()
                self.assertFalse(status["running"])
                ended = status["last_end"]
                self.assertEqual((ended["reason"], ended["look"]), ("foreign", "none"))
                self.assertEqual(client.calls[before:], [])
                for _ in range(3):
                    self.clock.advance(2)
                    runtime.paint("pendant")
                self.assertEqual(client.calls[before:], [])
                self.assertEqual(runtime.api.status()["last_end"], ended)

    def test_handoff_does_not_acquire_or_restore_ownership(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                f = Fixture(self, recovery_profile=False).ready()
                self.assertIsNone(f.adapter.frame_handoff(cancel=cancel).error)
                f.observation("up", on=False)
                self.assertEqual(f.foreign, 0)  # before the first owned frame
                self.assertFalse(f.adapter._owned)
                self.assertIsNone(f.call("apply_step", PlaySettings(), 0).error)
                self.assertTrue(f.adapter._owned)
                self.assertIsNone(f.adapter.frame_handoff(cancel=cancel).error)
                self.assertTrue(f.adapter._owned)
                f.adapter.cancel()  # a real boundary clears retained ownership
                f.adapter.frame_handoff(cancel=cancel)
                f.observation("up", on=False)
                self.assertEqual(f.foreign, 0)
                self.assertFalse(f.adapter._owned)

    def test_profile_clears_ownership_even_when_keep_ownership_is_requested(self):
        for method in ("cancel", "clear_frame"):
            with self.subTest(method=method):
                f = Fixture(self, recovery_profile=True).ready()
                self.assertIsNone(f.call("apply_step", PlaySettings(), 0).error)
                self.assertTrue(f.adapter._owned)
                self.assertIsNone(getattr(f.adapter, method)(keep_ownership=True).error)
                self.assertFalse(f.adapter._owned)
                self.assertIsNone(f.adapter.pendant_snapshot()["sent"])
                if method == "cancel":
                    self.assertIsNone(f.adapter._owned_brightness)

    def test_clear_frame_releases_unacknowledged_foreign_fence(self):
        f = Fixture(self, recovery_profile=False).ready()
        self.assertIsNone(f.call("apply_step", PlaySettings(), 0).error)
        self.assertTrue(f.adapter._owned)
        f.client.message(f.binding.topics[0] + "/set", dict(state="OFF"))
        self.assertGreater(f.adapter._foreign_frame_pending, 0)
        before = len(f.client.calls)
        self.assertEqual(f.call("apply_step", PlaySettings(), .1).error, "deadline-exceeded")
        self.assertEqual(len(f.client.calls), before)
        # No controller acknowledgement or cancel: clear_frame is the backup
        # boundary that releases an old run's outstanding detection fence.
        self.assertIsNone(f.adapter.clear_frame().error)
        self.assertEqual(f.adapter._foreign_frame_pending, 0)
        self.assertFalse(f.adapter._owned)
        self.assertIsNone(f.adapter.pendant_snapshot()["sent"])
        f.clock.advance(1)  # respect the ordinary frame dispatch floor
        self.assertIsNone(f.call("apply_step", PlaySettings(), .2).error)
        self.assertEqual(len(f.client.calls), before + 2)

    def test_probe_e_queued_off_survives_settings_generation_bump(self):
        runtime, adapter, client = self.playing()
        self.clock.advance(1.5)  # outside M1's recent-output window
        preflight = runtime.api.preflight
        fired = []
        def incoming(*args, **kwargs):
            if not fired:
                fired.append(True)
                self.command(adapter, client, dict(state="OFF"))
            return preflight(*args, **kwargs)
        with patch.object(runtime.api, "preflight", incoming):
            self.assertEqual(self.post(runtime, "/api/settings", brightness=60)[0], 200)
        runtime.process_events()
        ended = runtime.api.status()["last_end"]
        self.assertFalse(runtime.api.status()["running"])
        self.assertEqual((ended["reason"], ended["look"]), ("foreign", "none"))
        before = len(client.calls)
        for _ in range(3):
            self.clock.advance(2)
            runtime.paint("pendant")
            runtime.process_events()
        self.assertEqual(len(client.calls), before)
        self.assertEqual(runtime.api.status()["last_end"], ended)

    def test_probe_c_off_report_then_late_frame_on_repairs_once(self):
        for drain in (False, True):
            with self.subTest(drain_before_report=drain):
                runtime, adapter, client = self.playing()
                before = len(client.calls)
                self.command(adapter, client, dict(state="OFF"))
                if drain:
                    runtime.process_events()
                for state in ("OFF", "ON"):
                    self.clock.advance(.1)
                    self.report(adapter, client, state)
                    runtime.process_events()
                ended = runtime.api.status()["last_end"]
                self.assertFalse(runtime.api.status()["running"])
                self.assertEqual((ended["reason"], ended["look"]), ("foreign", "none"))
                self.clock.advance(.8)
                runtime.paint("pendant")
                expected = [(adapter._binding.topics[0] + "/set", dict(state="OFF"),
                             dict(qos=0, retain=False))]
                self.assertEqual(client.calls[before:], expected)
                for state in ("OFF", "ON"):
                    self.report(adapter, client, state)
                    runtime.process_events()
                    self.clock.advance(2)
                    runtime.paint("pendant")
                self.assertEqual(client.calls[before:], expected)
                self.assertEqual(runtime.api.status()["last_end"], ended)

    def test_house_run_off_report_then_late_frame_on_repairs_once(self):
        runtime, adapter, client = self.playing()
        self.assertEqual(self.post(runtime, "/api/lights/participation", light="pendant", enabled=True)[0], 200)
        code, reply = self.post(runtime, "/api/house/start", program="rainbow")
        self.assertEqual((code, reply["results"][0]["outcome"]), (200, "accepted"))
        self.clock.advance(1)
        runtime.paint("pendant")
        self.assertTrue(adapter._owned)
        before = len(client.calls)
        self.command(adapter, client, b"OFF")
        runtime.process_events()
        for state in ("OFF", "ON"):
            self.clock.advance(.1)
            self.report(adapter, client, state)
            runtime.process_events()
        self.clock.advance(.8)
        runtime.paint("pendant")
        self.assertFalse(runtime.api.status()["running"])
        self.assertEqual(runtime.api.status()["last_end"]["reason"], "foreign")
        self.assertEqual(client.calls[before:], [(adapter._binding.topics[0] + "/set",
            dict(state="OFF"), dict(qos=0, retain=False))])
        self.clock.advance(2)
        runtime.paint("pendant")
        self.assertEqual(len(client.calls), before + 1)

    def test_probe_d_own_off_echo_after_quick_start_is_ignored(self):
        for correction in (False, True):
            with self.subTest(correct_off=correction):
                runtime, adapter, client = self.playing()
                if correction:
                    self.command(adapter, client, dict(state="OFF"))
                    self.clock.advance(.7)
                    runtime.paint("pendant")
                    self.assertEqual(client.calls[-1][1], dict(state="OFF"))
                else:
                    self.clock.advance(1)
                    self.assertEqual(self.post(runtime, "/api/stop", look="off")[0], 200)
                self.clock.advance(.4)  # first frame clears its one-second floor
                self.assertEqual(self.post(runtime, "/api/start")[0], 200)
                runtime.paint("pendant")
                self.assertTrue(adapter._owned)
                self.clock.advance(.1)
                self.report(adapter, client, "OFF")
                runtime.process_events()
                self.assertTrue(runtime.api.status()["running"])
                # The fixed own-OFF lag must expire; a later OFF is foreign.
                self.clock.advance(3)
                self.report(adapter, client, "OFF")
                runtime.process_events()
                self.assertFalse(runtime.api.status()["running"])
                self.assertEqual(runtime.api.status()["last_end"]["reason"], "foreign")

    def test_correction_off_echo_window_is_two_seconds_after_handoff(self):
        self._own_off_echo_window(correction=True, window=2, ignored_at=1.5)

    def test_two_second_off_look_echo_window_is_three_seconds_after_handoff(self):
        self._own_off_echo_window(correction=False, window=3, ignored_at=2.9)

    def _own_off_echo_window(self, *, correction, window, ignored_at):
        runtime, adapter, client = self.playing()
        if correction:
            self.command(adapter, client, dict(state="OFF"))
            self.clock.advance(.7)
            runtime.paint("pendant")
            self.assertEqual(client.calls[-1][1], dict(state="OFF"))
        else:
            self.clock.advance(1)
            self.assertEqual(self.post(runtime, "/api/stop", look="off")[0], 200)
            self.assertTrue(all(body == dict(state="OFF", transition=2)
                                for _, body, _ in client.calls[-2:]))
        handoff = self.clock().mono
        self.clock.advance(.4)
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        runtime.paint("pendant")
        self.assertTrue(adapter._owned)
        self.clock.advance(handoff + ignored_at - self.clock().mono)
        before = len(client.calls)
        self.report(adapter, client, "OFF")
        runtime.process_events()
        self.assertTrue(runtime.api.status()["running"])
        # At the boundary the echo is still ignored; just beyond it, the same
        # report must end the new run without publishing another command.
        self.clock.advance(handoff + window - self.clock().mono)
        self.report(adapter, client, "OFF")
        runtime.process_events()
        self.assertTrue(runtime.api.status()["running"])
        self.clock.advance(.001)
        self.report(adapter, client, "OFF")
        runtime.process_events()
        ended = runtime.api.status()["last_end"]
        self.assertFalse(runtime.api.status()["running"])
        self.assertEqual((ended["reason"], ended["look"]), ("foreign", "none"))
        self.assertEqual(len(client.calls), before)

    def foreign_off_then_start(self, value=None, *, lamps=(0, 1), suffix="", gap=1):
        """A person's off ends the run; a new run owns both lamps `gap` later."""
        runtime, adapter, client = self.playing()
        arrived = self.clock().mono
        for lamp in lamps:
            self.command(adapter, client, dict(state="OFF") if value is None else value, lamp, suffix)
        runtime.process_events()
        self.assertFalse(runtime.api.status()["running"])
        self.assertEqual(runtime.api.status()["last_end"]["reason"], "foreign")
        self.clock.advance(gap)
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        runtime.paint("pendant")
        self.assertTrue(adapter._owned)
        return runtime, adapter, client, arrived

    def test_late_report_of_a_foreign_off_does_not_end_the_next_run(self):
        # OPS-1085: bound lamps report a person's off up to about 2 s later.
        for value, suffix in ((dict(state="OFF"), ""), (b"OFF", "/state"), (dict(brightness=0), ""),
                              (dict(state="TOGGLE"), "")):
            for lamp in (0, 1):
                with self.subTest(value=value, suffix=suffix, lamp=lamp):
                    runtime, adapter, client, arrived = self.foreign_off_then_start(value, suffix=suffix)
                    for at in (1.1, 2.1, 2.699):
                        self.clock.advance(arrived + at - self.clock().mono)
                        self.report(adapter, client, "OFF", lamp)
                        runtime.process_events()
                        self.assertTrue(runtime.api.status()["running"], at)
                        self.assertTrue(adapter._owned)
                    # Just beyond the window the same report is a new off.
                    before = len(client.calls)
                    self.clock.advance(.002)
                    self.report(adapter, client, "OFF", lamp)
                    runtime.process_events()
                    ended = runtime.api.status()["last_end"]
                    self.assertFalse(runtime.api.status()["running"])
                    self.assertEqual((ended["reason"], ended["look"]), ("foreign", "none"))
                    self.assertEqual(len(client.calls), before)

    def test_second_foreign_off_inside_the_report_window_still_ends_the_run(self):
        for lamp in (0, 1):
            with self.subTest(lamp=lamp):
                runtime, adapter, client, arrived = self.foreign_off_then_start()
                self.clock.advance(.5)
                self.report(adapter, client, "OFF", lamp)  # late report of the first off
                runtime.process_events()
                self.assertTrue(runtime.api.status()["running"])
                self.command(adapter, client, dict(state="OFF"), lamp)  # switched off again
                self.assertLess(self.clock().mono, arrived + 2.7)
                runtime.process_events()
                ended = runtime.api.status()["last_end"]
                self.assertFalse(runtime.api.status()["running"])
                self.assertEqual((ended["at"], ended["reason"], ended["look"]), (self.clock().wall, "foreign", "none"))
                before = len(client.calls)
                for _ in range(5):  # the frame was recent: exactly one M1 OFF, this lamp only
                    self.clock.advance(1)
                    runtime.paint("pendant")
                self.assertEqual(client.calls[before:], [(adapter._binding.topics[lamp] + "/set",
                    dict(state="OFF"), dict(qos=0, retain=False))])
                self.assertFalse(runtime.api.status()["running"])

    def test_foreign_off_report_window_includes_its_exact_end(self):
        for origin in (32.0, 100.1, 12345.678):
            with self.subTest(origin=origin):
                f = Fixture(self, recovery_profile=False).ready()
                f.clock.mono = origin
                f.client.message(f.binding.topics[0] + "/set", dict(state="OFF"))
                self.assertEqual(f.foreign, 1)
                f.adapter._owned = True  # a later run
                f.clock.mono = origin + 2.7
                f.client.message(f.binding.topics[0], dict(state="OFF"))
                self.assertEqual(f.foreign, 1)
                f.clock.mono = math.nextafter(origin + 2.7, math.inf)
                f.client.message(f.binding.topics[0], dict(state="OFF"))
                self.assertEqual(f.foreign, 2)

    def test_foreign_off_around_own_off_handoff_keeps_its_report_window(self):
        for moment in ("before-submission", "during-receipt"):
            with self.subTest(moment=moment):
                runtime, adapter, client = self.playing()
                self.command(adapter, client, dict(state="OFF"))
                self.clock.advance(.7)
                second, receipt = [], Receipt()
                def incoming():
                    receipt.hook = lambda: None
                    if not second:
                        self.clock.advance(.01)
                        second.append(self.clock().mono)
                        self.command(adapter, client, dict(state="OFF"))
                        self.clock.advance(.001)
                client.script = [receipt]
                allow = adapter._allow
                def allowing(**kwargs):
                    allow(**kwargs)
                    if moment == "before-submission" and adapter._pending:
                        incoming()  # the lamp's last check has passed; nothing is submitted yet
                if moment == "during-receipt":
                    receipt.hook = incoming
                before = len(client.calls)
                with patch.object(adapter, "_allow", allowing):
                    runtime.paint("pendant")  # the correction OFF
                self.assertEqual(len(client.calls), before + 1)
                self.assertEqual(client.calls[-1][1], dict(state="OFF"))
                self.assertEqual(len(second), 1)
                self.clock.advance(1)
                self.assertEqual(self.post(runtime, "/api/start")[0], 200)
                runtime.paint("pendant")
                self.assertTrue(adapter._owned)
                for at, running in ((2.07, True), (2.69, True), (2.71, False)):
                    self.clock.advance(second[0] + at - self.clock().mono)
                    self.assertGreater(self.clock().mono, adapter._own_off_until["up"])
                    self.report(adapter, client, "OFF")
                    runtime.process_events()
                    self.assertIs(runtime.api.status()["running"], running, at)

    def test_off_after_the_last_handoff_check_still_settles_by_its_report(self):
        runtime, adapter, client = self.playing()
        self.clock.advance(2)
        retire, check, retired, done = adapter._retire_handed, adapter._check, [], []
        def retiring(context):
            saved = retire(context)
            retired.append(True)
            return saved
        def checking(context, generation=None):
            check(context, generation)
            if retired and not done:  # the last check passed; ownership is not set yet
                done.append(True)
                self.command(adapter, client, dict(state="OFF"))
                runtime.process_events()
        before = len(client.calls)
        with patch.object(adapter, "_retire_handed", retiring), patch.object(adapter, "_check", checking):
            runtime.paint("pendant")
        self.assertEqual(len(done), 1)
        self.assertEqual(len(client.calls), before + 2)
        self.assertFalse(runtime.api.status()["running"])
        self.assertEqual(runtime.api.status()["last_end"]["reason"], "foreign")
        self.clock.advance(.3)
        self.report(adapter, client, "OFF")  # the lamp is off: no correction is needed
        for _ in range(5):
            self.clock.advance(1)
            runtime.paint("pendant")
        self.assertEqual(len(client.calls), before + 2)

    def test_foreign_off_report_window_is_per_lamp_and_only_follows_an_off(self):
        for value, lamps, reported in ((dict(state="OFF"), (0,), 1), (dict(state="OFF"), (1,), 0),
                                       (dict(state="ON", color_temp=300), (0, 1), 0),
                                       (dict(brightness=120), (0, 1), 1)):
            with self.subTest(value=value, lamps=lamps, reported=reported):
                runtime, adapter, client, _ = self.foreign_off_then_start(value, lamps=lamps)
                self.clock.advance(.5)
                self.report(adapter, client, "OFF", reported)
                runtime.process_events()
                self.assertFalse(runtime.api.status()["running"])
                self.assertEqual(runtime.api.status()["last_end"]["reason"], "foreign")

    def test_set_power_own_off_window_clamps_transition_to_one_to_two_seconds(self):
        for transition, window in ((0, 2), (.5, 2), (1, 2), (1.5, 2.5), (2, 3), (3600, 3)):
            with self.subTest(transition=transition):
                f = Fixture(self, recovery_profile=False).ready()
                self.assertIsNone(f.call("set_power", False, transition=transition).error)
                handoff = f.clock().mono
                self.assertTrue(all(body == dict(state="OFF", transition=transition)
                                    for _, body, _ in f.client.calls))
                f.clock.advance(.4)
                self.assertIsNone(f.call("apply_step", PlaySettings(), 0).error)
                f.clock.advance(handoff + window - .1 - f.clock().mono)
                f.client.message(f.binding.topics[0], dict(state="OFF"))
                self.assertEqual(f.foreign, 0)
                self.assertTrue(f.adapter._owned)
                f.clock.advance(.101)
                f.client.message(f.binding.topics[0], dict(state="OFF"))
                self.assertEqual(f.foreign, 1)
                self.assertFalse(f.adapter._owned)

    def test_report_suppression_is_per_lamp_and_last_report_before_due_wins(self):
        for reports in (("OFF",), ("OFF", "ON", "OFF"), ("ON", "OFF")):
            with self.subTest(reports=reports):
                runtime, adapter, client = self.playing()
                before = len(client.calls)
                self.command(adapter, client, b"OFF")
                self.command(adapter, client, b"ON", 1)
                runtime.process_events()
                for state in reports:
                    self.clock.advance(.1)
                    self.report(adapter, client, state)
                    runtime.process_events()
                self.clock.advance(.8)
                runtime.paint("pendant")
                self.assertEqual(client.calls[before:], [(adapter._binding.topics[1] + "/set",
                    dict(color_temp=427, transition=2), dict(qos=0, retain=False))])
                self.assertIsNone(runtime.pendant_foreign)

    def test_on_report_after_correction_due_does_not_revive_suppressed_off(self):
        runtime, adapter, client = self.playing()
        before = len(client.calls)
        self.command(adapter, client, b"OFF")
        runtime.process_events()
        self.clock.advance(.1)
        self.report(adapter, client, "OFF")
        runtime.process_events()
        self.clock.advance(.7)
        self.report(adapter, client, "ON")
        runtime.process_events()
        runtime.paint("pendant")
        self.assertEqual(len(client.calls), before)
        self.assertIsNone(runtime.pendant_foreign)

    def test_off_report_also_suppresses_pending_bare_on_correction(self):
        runtime, adapter, client = self.playing()
        before = len(client.calls)
        self.command(adapter, client, b"ON")
        self.clock.advance(.1)
        self.report(adapter, client, "OFF")
        runtime.process_events()
        self.clock.advance(.7)
        runtime.paint("pendant")
        self.assertEqual(len(client.calls), before)

    def test_owner_stop_and_house_look_explicitly_mark_owner_intent(self):
        runtime, adapter, client = self.playing()
        original = adapter.set_power
        seen = []
        def power(on, *, owner_intent=False, **kwargs):
            seen.append(owner_intent)
            return original(on, owner_intent=owner_intent, **kwargs)
        with patch.object(adapter, "set_power", power):
            self.assertEqual(self.post(runtime, "/api/stop", look="off")[0], 200)
            self.clock.advance(1)
            self.assertEqual(self.post(runtime, "/api/lights/participation", light="pendant", enabled=True)[0], 200)
            self.assertEqual(self.post(runtime, "/api/house/start", program="rainbow")[0], 200)
            self.assertEqual(self.post(runtime, "/api/house/stop", look="off")[0], 200)
        self.assertEqual(seen, [True, True])

    def test_probe_d_off_before_first_frame_does_not_end_run(self):
        runtime, adapter, mqtt = self.pendant_runtime(recovery_profile=False)
        self.active_runtime = runtime
        self.assertEqual(self.post(runtime, "/api/start")[0], 200)
        self.report(adapter, mqtt.clients[-1], "OFF")
        runtime.process_events()
        self.assertTrue(runtime.api.status()["running"])
        self.assertIsNone(runtime.api.status()["last_end"])
        self.paint_no_profile_frames(runtime, adapter, mqtt.clients[-1], 1)

    def test_probe_d_idle_off_report_does_not_cancel_owner_look(self):
        runtime, adapter, mqtt = self.pendant_runtime(recovery_profile=False)
        self.active_runtime = runtime
        client = mqtt.clients[-1]
        self.assertEqual(self.post(runtime, "/api/stop", look="off")[0], 200)
        self.clock.advance(4)  # even outside the own-OFF window, idle is not owned
        receipt = Receipt()
        def incoming():
            receipt.hook = lambda: None
            self.report(adapter, client, "OFF")
        receipt.hook = incoming
        client.script = [receipt]
        before = len(client.calls)
        self.assertEqual(self.post(runtime, "/api/stop", look="default")[0], 200)
        self.assertEqual(len(client.calls), before + 2)
        self.assertTrue(all(body["state"] == "ON" for _, body, _ in client.calls[before:]))
        self.assertIsNone(adapter.snapshot().quarantine)

    def test_queued_detection_is_fenced_by_new_start_or_stop(self):
        for start in (False, True):
            with self.subTest(start=start):
                runtime, adapter, client = self.playing()
                self.command(adapter, client, dict(state="OFF"))
                # Simulate a later accepted boundary before the queue is drained.
                with runtime.api.lock:
                    if start:
                        runtime.api.begin("pendant", self.clock())
                    else:
                        runtime.api.clear("pendant", self.clock(), "user", "off")
                runtime.process_events()
                self.assertEqual(runtime.api.status()["running"], start)
                self.assertIsNone(runtime.pendant_foreign)
                if not start:
                    self.assertEqual(runtime.api.status()["last_end"]["reason"], "user")

    def test_recent_step_repeats_off_once_for_each_effective_off_lamp(self):
        runtime, adapter, client = self.playing()
        before = len(client.calls)
        self.clock.advance(.99)
        self.command(adapter, client, dict(state="OFF"))
        self.clock.advance(.1)
        self.command(adapter, client, b"OFF", 1, "/state")
        runtime.process_events()
        self.clock.advance(.69)
        runtime.paint("pendant")
        self.assertEqual(len(client.calls), before)
        self.clock.advance(.02)
        runtime.paint("pendant")
        expected = [(topic + "/set", dict(state="OFF"), dict(qos=0, retain=False))
                    for topic in adapter._binding.topics]
        self.assertEqual(client.calls[before:], expected)
        self.clock.advance(10)
        runtime.paint("pendant")
        self.assertEqual(client.calls[before:], expected)
        self.assertIsNone(runtime.pendant_foreign)
        self.assertIsNone(adapter.snapshot().quarantine)

    def test_effective_off_toggle_and_zero_brightness(self):
        for value, suffix in ((dict(state="TOGGLE"), ""), (b"TOGGLE", "/state"),
                              (dict(brightness=0), ""), (dict(state="ON", brightness=0), ""),
                              (b"0", "/brightness")):
            with self.subTest(value=value, suffix=suffix):
                runtime, adapter, client = self.playing()
                before = len(client.calls)
                self.command(adapter, client, value, suffix=suffix)
                self.clock.advance(.7)
                runtime.paint("pendant")
                self.assertEqual(client.calls[before:], [(adapter._binding.topics[0] + "/set",
                    dict(state="OFF"), dict(qos=0, retain=False))])

    def test_old_step_does_not_repeat_foreign_off(self):
        runtime, adapter, client = self.playing()
        before = len(client.calls)
        self.clock.advance(1)
        self.command(adapter, client, dict(state="OFF"))
        self.clock.advance(.7)
        runtime.paint("pendant")
        self.assertEqual(len(client.calls), before)
        self.assertEqual(runtime.api.status()["last_end"]["reason"], "foreign")

    def test_later_on_suppresses_off_correction(self):
        for coloured in (False, True):
            with self.subTest(coloured=coloured):
                runtime, adapter, client = self.playing()
                before = len(client.calls)
                self.command(adapter, client, b"OFF")
                runtime.process_events()
                self.clock.advance(.6)
                self.command(adapter, client, dict(state="ON", **(dict(color_temp=300) if coloured else {})))
                self.clock.advance(.7)
                runtime.paint("pendant")
                expected = [] if coloured else [(adapter._binding.topics[0] + "/set",
                    dict(color_temp=427, transition=2), dict(qos=0, retain=False))]
                self.assertEqual(client.calls[before:], expected)

    def test_mixed_off_and_on_corrections_share_one_dispatch(self):
        runtime, adapter, client = self.playing()
        before = len(client.calls)
        self.command(adapter, client, b"OFF")
        self.command(adapter, client, b"ON", 1)
        self.clock.advance(.7)
        runtime.paint("pendant")
        self.assertEqual(client.calls[before:], [
            (adapter._binding.topics[0] + "/set", dict(state="OFF"), dict(qos=0, retain=False)),
            (adapter._binding.topics[1] + "/set", dict(color_temp=427, transition=2), dict(qos=0, retain=False))])

    def test_step_handed_during_foreign_arrival_is_corrected(self):
        # Gate probe 1: a person's /set during is_published is a handed frame,
        # and the Paho callback must return even while paint holds api.lock.
        runtime, adapter, client = self.playing()
        self.clock.advance(2)  # previous frame alone is too old for M1
        before = len(client.calls)
        receipt = Receipt()
        done = threading.Event()
        threads = []
        def once():
            receipt.hook = lambda: None
            def incoming():
                try:
                    self.command(adapter, client, dict(state="OFF"))
                finally:
                    done.set()
            worker = threading.Thread(target=incoming)
            threads.append(worker)
            worker.start()
            self.assertTrue(done.wait(1), "MQTT callback blocked on api.lock")
            self.clock.advance(.2)
        receipt.hook = once
        client.script = [receipt]
        try:
            with runtime.api.lock:
                runtime.paint("pendant")
        finally:
            for worker in threads:
                worker.join(1)
        self.assertTrue(done.is_set())
        self.assertTrue(receipt.published)
        self.assertIsNone(adapter.snapshot().quarantine)
        self.assertEqual(len(client.calls), before + 1)  # second frame lamp fenced
        self.assertEqual(client.calls[-1][1]["state"], "ON")
        status = runtime.api.status()
        self.assertFalse(status["running"])
        self.assertEqual(status["last_end"]["reason"], "foreign")
        self.assertEqual(status["last_end"]["look"], "none")
        self.clock.advance(.7)
        runtime.paint("pendant")
        self.assertEqual(client.calls[before + 1:], [(adapter._binding.topics[0] + "/set",
            dict(state="OFF"), dict(qos=0, retain=False))])
        self.clock.advance(5)
        runtime.paint("pendant")
        self.assertEqual(len(client.calls), before + 2)

    def test_gate_probe_off_report_stops_without_another_publish(self):
        # Gate probe 2 inverted by approved A11, including the full Z2M report.
        runtime, adapter, client = self.playing()
        self.clock.advance(3)
        with patch.object(runtime.api, "clear", wraps=runtime.api.clear) as clear:
            for topic in adapter._binding.topics:
                client.message(topic, dict(state="OFF", brightness=94, color_mode="hs",
                                           color=dict(hue=30, saturation=100)))
            runtime.process_events()
            ended = runtime.api.status()["last_end"]
            before = len(client.calls)
            for _ in range(5):
                self.clock.advance(2)
                runtime.paint("pendant")
                runtime.process_events()
            self.assertEqual(len(client.calls), before)
            self.assertEqual(clear.call_count, 1)
            self.assertEqual(ended["reason"], "foreign")
            self.assertEqual(ended["look"], "none")
            self.assertEqual(runtime.api.status()["last_end"], ended)
            self.assertFalse(runtime.api.status()["running"])

    def test_event_drained_before_handoff_still_retires_and_corrects_once(self):
        runtime, adapter, client = self.playing()
        self.clock.advance(2)
        receipt = Receipt()
        def once():
            receipt.hook = lambda: None
            self.command(adapter, client, b"OFF")
            runtime.process_events()  # scheduler wins before this receipt hands
            self.assertFalse(runtime.api.status()["running"])
            self.clock.advance(.2)
        receipt.hook = once
        client.script = [receipt]
        before = len(client.calls)
        runtime.paint("pendant")
        self.assertTrue(receipt.published)
        self.assertIsNone(adapter.snapshot().quarantine)
        self.assertFalse(adapter._journal_failed)
        self.assertEqual(adapter._pending, {})
        self.assertEqual(runtime.api.status()["last_end"]["reason"], "foreign")
        self.clock.advance(.7)
        runtime.paint("pendant")
        self.assertEqual(client.calls[before + 1:], [(adapter._binding.topics[0] + "/set",
            dict(state="OFF"), dict(qos=0, retain=False))])
        self.clock.advance(5)
        runtime.paint("pendant")
        self.assertEqual(len(client.calls), before + 2)

    def test_off_report_in_correction_window_suppresses_all_output(self):
        for drain in (False, True):
            with self.subTest(drain_before_report=drain):
                runtime, adapter, client = self.playing()
                before = len(client.calls)
                with patch.object(runtime.api, "clear", wraps=runtime.api.clear) as clear:
                    self.command(adapter, client, b"OFF")
                    if drain:
                        runtime.process_events()
                    self.clock.advance(.3)
                    client.message(adapter._binding.topics[0], dict(state="OFF"))
                    runtime.process_events()
                    ended = runtime.api.status()["last_end"]
                    for _ in range(5):
                        self.clock.advance(1)
                        runtime.paint("pendant")
                    self.assertEqual(clear.call_count, 1)
                    self.assertEqual(ended["reason"], "foreign")
                    self.assertEqual(ended["look"], "none")
                    self.assertEqual(runtime.api.status()["last_end"], ended)
                    self.assertEqual(len(client.calls), before)
                    self.assertIsNone(runtime.pendant_foreign)

    def test_on_colour_and_startup_cache_on_reports_leave_run_alone(self):
        runtime, adapter, client = self.playing()
        for retain, report in ((False, dict(state="ON")),
                               (False, dict(color_temp=370)),
                               (False, dict(color=dict(hue=240, saturation=100))),
                               # cache_state=true can replay an unretained ON
                               (False, dict(state="ON", brightness=94, color_mode="hs",
                                            color=dict(hue=30, saturation=100))),
                               (True, dict(state="ON"))):
            for topic in adapter._binding.topics:
                client.message(topic, report, retain=retain)
            runtime.process_events()
            self.assertTrue(runtime.api.status()["running"])
            self.assertIsNone(runtime.api.status()["last_end"])
            self.assertIsNone(runtime.pendant_foreign)
        self.paint_no_profile_frames(runtime, adapter, client, 2)


class NoProfileReceipt(unittest.TestCase):
    def test_empty_boot_identity_stays_trusted_across_quarantine_restart(self):
        for fallback in (False, True):
            with self.subTest(sysctl_fallback=fallback):
                # Exercise the actual normalizer on each platform path.
                with patch("service.adapters.pendant.Path.read_text", return_value=" \n",
                           side_effect=OSError() if fallback else None), patch(
                        "service.adapters.pendant.subprocess.check_output", return_value=b" \n"):
                    f = Fixture(self, recovery_profile=False).ready()
                    self.assertIsNone(f.adapter._boot)
                    f.uncertain()
                    f.drain()
                    f.call("tick")
                    self.assertIsNone(f.store.value["no_profile_hold"]["boot"])
                    f.adapter.close()
                    restarted = Fixture(self, recovery_profile=False, store=f.store).ready()
                self.assertFalse(restarted.adapter._journal_untrusted)
                self.assertFalse(restarted.adapter._journal_failed)
                self.assertIsNotNone(restarted.adapter.snapshot().quarantine)
                self.assertEqual(restarted.client.calls, [])

    def test_recent_output_counts_frames_and_warm_looks_but_not_off(self):
        f = Fixture(self, recovery_profile=False).ready()
        self.assertIsNone(f.call("set_power", False).error)
        self.assertFalse(f.adapter.recent_output(f.clock().mono))
        f.clock.advance(1)
        self.assertIsNone(f.call("set_power", True).error)
        self.assertTrue(f.adapter.recent_output(f.clock().mono))
        f.clock.advance(1)
        self.assertIsNone(f.call("set_power", False).error)
        self.assertFalse(f.adapter.recent_output(f.clock().mono))
        self.assertIsNone(f.call("apply_step", PlaySettings(), 0).error)
        self.assertTrue(f.adapter.recent_output(f.clock().mono))
        f.clock.advance(1)
        self.assertIsNone(f.call("correct_off", ("up",)).error)
        self.assertFalse(f.adapter.recent_output(f.clock().mono))
        f.clock.advance(1)
        self.assertIsNone(f.call("correct_bare_on", ("up",)).error)
        self.assertFalse(f.adapter.recent_output(f.clock().mono))

    def test_gate_probe_queued_then_foreign_is_known_partial_without_quarantine(self):
        f = Fixture(self, recovery_profile=False).ready()
        frame = ColourFrame(0, PlaySettings(), (Sample("up", dict(ct=370)), Sample("down", dict(ct=370))))
        self.assertIsNone(f.call("apply_colours", frame).error)
        f.clock.advance(1)
        receipt = Receipt()
        def once():
            receipt.hook = lambda: None
            f.client.message(f.binding.topics[0] + "/set", dict(state="OFF"))
        receipt.hook = once
        f.client.script = [receipt]
        before = len(f.client.calls)
        result = f.call("apply_colours", frame)
        self.assertTrue(receipt.published)
        self.assertEqual((result.outcome, result.components), ("known-partial", ("accepted", "not-sent")))
        self.assertEqual(result.error, "deadline-exceeded")
        self.assertIsNone(f.adapter.snapshot().quarantine)
        self.assertEqual(len(f.client.calls), before + 1)
        self.assertEqual(f.foreign, 1)

    def test_foreign_during_receipt_wait_does_not_remove_the_deadline(self):
        f = Fixture(self, recovery_profile=False).ready()
        receipt = Receipt(published=False)
        def expire():
            receipt.hook = lambda: None
            f.client.message(f.binding.topics[0] + "/set", dict(state="OFF"))
            f.clock.advance(3)
        receipt.hook = expire
        f.client.script = [receipt]
        result = f.call("apply_step", PlaySettings(), 0)
        self.assertEqual((result.outcome, result.error), ("uncertain", "ambiguous-command"))
        self.assertIsNotNone(f.adapter.snapshot().quarantine)
        self.assertEqual(len(f.client.calls), 1)
