"""Binding amendment regressions. All authorities and devices are synthetic."""

from copy import deepcopy
from dataclasses import replace
import threading
import unittest

from service.adapters.base import AdapterError
from service.adapters.home_assistant import HTTPReply, HABinding, HomeAssistantClient
from test_adapter_ha_shared import fixture, frame
from ha_test_support import HAErrorAssertions as ErrorAssertions, call as ha_call, returned, components


class AmendmentRegressions(ErrorAssertions, unittest.TestCase):
    def test_push_echo_after_empty_reply_is_associated_without_attribution(self):
        for sky in (False, True):
            ended = []
            adapter, client, core, clock = fixture(sky=sky, ended=ended)
            client.dedicated_user = "reference_user"
            client.subscribe()
            core.push_after_reply = True
            original = core.http
            def push(method, path, body, timeout):
                reply = original(method, path, body, timeout)
                return HTTPReply(200, []) if method == "POST" else reply
            core.http = push
            accepted = ha_call(adapter, 'apply_colours', frame(adapter))
            core.flush_push()
            state = deepcopy(core._states[client.binding.entities[0]])
            adapter.poll_events()
            self.assertEqual(adapter.read_frame()["frame"], accepted)
            self.assertEqual(ended, [])
            self.assertEqual(client.classify(client.binding.entities[0], state), "unclassified")

    def test_derived_reply_entries_do_not_poison_accepted_command(self):
        adapter, client, core, clock = fixture()
        original = core.http
        def derived(method, path, body, timeout):
            reply = original(method, path, body, timeout)
            if method == "POST":
                return HTTPReply(200, reply.value + [dict(entity_id="light.derived_reference",
                    state="on", attributes={}, context=dict(id="derived"))])
            return reply
        core.http = derived
        ha_call(adapter, 'apply_colours', frame(adapter))
        self.assertEqual(returned(adapter).outcome, "accepted")
        self.assertFalse(adapter.observe().ambiguous)
        self.assertNotIn("light.derived_reference", client._states)
        self.assertFalse(any(entity == "light.derived_reference" for entity, _ in client._echoes))

    def test_cancelled_accepted_reply_stays_accepted_and_stop_can_send(self):
        for sky in (False, True):
            adapter, client, core, clock = fixture(sky=sky)
            core.after = lambda *args: adapter.cancel()
            self.assertRefused("deadline-exceeded", lambda: ha_call(adapter, 'apply_colours', frame(adapter)))
            self.assertEqual(returned(adapter).outcome, "accepted")
            self.assertTrue(returned(adapter).cancelled)
            self.assertFalse(adapter.observe().ambiguous)
            self.assertIsNone(adapter.read_frame()["frame"])
            core.after = None
            ha_call(adapter, 'set_power', False)
            self.assertEqual(len(core.calls), 2)

    def test_power_contradiction_even_under_reused_exact_context_cancels(self):
        ended = []
        adapter, client, core, clock = fixture(ended=ended)
        client.subscribe()
        ha_call(adapter, 'apply_colours', frame(adapter))
        adapter.poll_events()
        state = deepcopy(core._states[client.binding.entities[0]])
        state["state"] = "off"
        core.emit(state=state)
        adapter.poll_events()
        self.assertIsNone(adapter.read_frame()["frame"])
        self.assertEqual(ended, [True])
        self.assertEqual(len(core.calls), 1)

    def test_context_partial_user_parent_and_bare_string_updates(self):
        adapter, client, core, clock = fixture()
        client.subscribe()
        entity, sid = client.binding.entities[0], client._subscription
        for update in (dict(id="first", user_id="reference_user", parent_id="reference_parent"),
                       "second", dict(parent_id=None)):
            core._wire.push(dict(type="event", id=sid, event={"c": {entity: {"+": {"c": update}}}}))
            state = client.poll_events()[entity][0]
        self.assertEqual(state["context"], dict(id="second", user_id="reference_user", parent_id=None))
        self.assertFalse(client.is_echo(entity, dict(context=dict(id=None))))

    def test_five_xx_is_uncertain_not_rejection(self):
        for sky in (False, True):
            adapter, client, core, clock = fixture(sky=sky)
            core.status = 500
            self.assertRefused("ambiguous-command", lambda: ha_call(adapter, 'apply_colours', frame(adapter)))
            self.assertEqual(returned(adapter).outcome, "uncertain")
            self.assertTrue(adapter.observe().ambiguous)

    def test_colour_mismatch_is_unclassified_without_conversion_review(self):
        adapter, client, core, clock = fixture()
        ha_call(adapter, 'apply_colours', frame(adapter))
        entity = client.binding.entities[0]
        state = deepcopy(core._states[entity])
        state["attributes"]["hs_color"] = [240, 20]
        state["attributes"]["brightness"] = 1
        self.assertEqual(client.classify(entity, state), "unclassified")

    def test_ct_only_does_not_claim_hs_colour_playback(self):
        adapter, client, core, clock = fixture()
        core.state(0, supported_color_modes=["color_temp"])
        clock.advance(5)
        ha_call(adapter, 'refresh', "health")
        self.assertFalse(adapter.capabilities().colour)
        self.assertRefused("unsupported", lambda: ha_call(adapter, 'apply_colours', frame(adapter)))
        ha_call(adapter, 'set_power', True, colour=dict(ct=370))
        self.assertIn("color_temp_kelvin", core.calls[-1].fields)

    def test_command_permit_alone_does_not_skip_health(self):
        adapter, client, core, clock = fixture()
        clock.advance(10)
        with adapter._command:
            ha_call(adapter, 'refresh', "health")
        self.assertEqual(adapter.observe().ha_health, clock().mono)

    def test_later_frame_preserves_power_and_brightness_ownership(self):
        adapter, client, core, clock = fixture()
        ha_call(adapter, 'apply_colours', frame(adapter))
        ha_call(adapter, 'apply_colours', frame(adapter, dict(hue=120, sat=100)))
        self.assertNotIn("brightness_pct", core.calls[-1].fields)
        changed = replace(frame(adapter), settings=replace(frame(adapter).settings, brightness=30))
        ha_call(adapter, 'apply_colours', changed)
        self.assertEqual(core.calls[-1].fields["brightness_pct"], 30)

    def test_idle_hue_start_reads_direct_guard_and_ha_cannot_replace_it(self):
        adapter, client, core, clock = fixture(hue=True)
        clock.advance(6)
        ha_call(adapter, 'apply_colours', frame(adapter))
        self.assertTrue(core.guard_reads)
        self.assertFalse(any(read[-1] == "guard" for read in core.reads))
        adapter._hue_guard = None
        clock.advance(5)
        ha_call(adapter, 'refresh', "health")
        self.assertRefused("sync-unknown", lambda: ha_call(adapter, 'set_power', False))
        self.assertEqual(len(core.calls), 1)

    def test_unavailable_event_during_pending_command_cancels_immediately(self):
        adapter, client, core, clock = fixture()
        client.subscribe()
        ha_call(adapter, 'apply_colours', frame(adapter))
        adapter.poll_events()
        observed = []
        def during(*args):
            state = deepcopy(core._states[client.binding.entities[0]])
            state["state"] = "unavailable"
            # First drain this command's ordinary echo, which is buffered.
            adapter.poll_events()
            core.emit(state=state)
            adapter.poll_events()
            observed.append(adapter.read_frame()["frame"])
        core.after = during
        self.assertRefused("deadline-exceeded", lambda: ha_call(adapter, 'apply_colours', frame(adapter)))
        self.assertEqual(observed, [None])
        self.assertFalse(adapter.observe().ambiguous)
        self.assertEqual(returned(adapter).outcome, "accepted")

    def test_history_includes_all_converted_accepted_commands(self):
        adapter, client, core, clock = fixture()
        ha_call(adapter, 'apply_colours', frame(adapter))
        old = deepcopy(core._states[client.binding.entities[0]])
        for hue in (120, 180, 240):
            clock.advance(1)
            ha_call(adapter, 'apply_colours', frame(adapter, dict(hue=hue, sat=100)))
        self.assertEqual(client.classify(client.binding.entities[0], old), "echo")
        # Null cannot acquire attribution even if accidentally present in cache.
        client._echoes.append((client.binding.entities[0], None))
        self.assertFalse(client.is_echo(client.binding.entities[0], dict(context=dict(id=None))))

    def test_fake_changes_are_compressed_and_context_id_is_a_bare_string(self):
        adapter, client, core, clock = fixture()
        client.subscribe()
        ha_call(adapter, 'apply_colours', frame(adapter))
        adapter.poll_events()
        ha_call(adapter, 'apply_colours', frame(adapter, dict(hue=120, sat=100)))
        message = core._wire.messages[0]
        delta = message["event"]["c"][client.binding.entities[0]]["+"]
        self.assertIsInstance(delta["c"], str)
        adapter.poll_events()
        self.assertEqual(client._states[client.binding.entities[0]][0]["context"]["id"], delta["c"])

    def test_binding_fence_detects_equal_content_replacement_by_identity(self):
        adapter, client, core, clock = fixture()
        captured = adapter._fence()
        client.binding = replace(client.binding)
        self.assertFalse(captured())
        self.assertFalse(adapter.observe().ha_bound)
        self.assertRefused("ha-unbound", lambda: ha_call(adapter, 'set_power', False))
        self.assertEqual(core.calls, [])

    def test_event_even_without_changed_fields_can_conservatively_cancel(self):
        adapter, client, core, clock = fixture()
        ha_call(adapter, 'apply_colours', frame(adapter))
        entity = client.binding.entities[0]
        state = deepcopy(core._states[entity])
        state["context"] = dict(id="unattributed")
        observation = (state, clock())
        adapter._seen_states[entity] = deepcopy(observation)
        adapter._consume_states({entity: observation}, event=True)
        self.assertIsNone(adapter.read_frame()["frame"])

    def test_reserved_observation_capacity_during_continuous_two_write_frames(self):
        adapter, client, core, clock = fixture(count=2, real_budget=True)
        # Distinct converted capabilities force two explicit light requests.
        core.state(1, supported_color_modes=["rgb"])
        clock.advance(5)
        ha_call(adapter, 'refresh', "health")
        successful = set()
        for _ in range(90):
            ha_call(adapter, 'apply_colours', frame(adapter))
            successful.add(adapter.observe().ha_health)
            self.assertLess(clock().mono - adapter.observe().ha_health, 30)
            self.assertEqual(adapter.truth().state, "ready")
            clock.advance(1)
        self.assertGreater(len(successful), 10)
        self.assertEqual(len(core.calls), 180)

    def test_waiters_are_fenced_before_permit_and_latest_look_wins(self):
        for cancel in (False, True):
            adapter, client, core, clock = fixture()
            class Permit:
                def __init__(self):
                    self.lock = threading.Lock()
                    self.lock.acquire()
                    self.queued = [threading.Event(), threading.Event()]
                    self.count = 0
                def acquire(self, *, timeout):
                    index = self.count
                    self.count += 1
                    self.queued[index].set()
                    return self.lock.acquire(timeout=timeout)
                def release(self):
                    self.lock.release()
            permit = Permit()
            adapter._command = permit
            outcomes = []
            def submit(hue):
                result = ha_call(adapter, 'apply_colours', frame(adapter, dict(hue=hue, sat=100)))
                outcomes.append((hue, result.error if hasattr(result, "error") else "accepted"))
            first = threading.Thread(target=submit, args=(60,))
            second = threading.Thread(target=submit, args=(120,))
            first.start()
            try:
                self.assertTrue(permit.queued[0].wait(2))
                if cancel:
                    adapter.cancel()
                else:
                    second.start()
                    self.assertTrue(permit.queued[1].wait(2))
            finally:
                permit.release()
                first.join(3)
                if second.ident:
                    second.join(3)
            self.assertFalse(first.is_alive())
            self.assertFalse(second.is_alive())
            self.assertIn((60, "deadline-exceeded"), outcomes)
            self.assertEqual(len(core.calls), 0 if cancel else 1)
            if not cancel:
                self.assertIn((120, "accepted"), outcomes)
                self.assertEqual(core.calls[0].fields["hs_color"], [120, 100])


if __name__ == "__main__":
    unittest.main()
