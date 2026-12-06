"""OPS-941 gate regressions using isolated MQTT, clocks and private fake stores."""

import threading
import unittest
from unittest.mock import patch

from service.adapters.base import ColourFrame, PlaySettings, Sample
from test_adapter_pendant import Fixture, Receipt
import test_v3_runtime_convergence as convergence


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
