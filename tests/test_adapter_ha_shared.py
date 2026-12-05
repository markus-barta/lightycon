"""Shared HA regressions: injected peers, real admission and no real devices."""

from copy import deepcopy
import json
import os
import struct
import threading
import unittest
from unittest.mock import Mock, patch

from service.adapters import base
from service.adapters.base import AdapterConfig, AdapterError, ColourFrame, PlaySettings, Sample
from service.adapters.home_assistant import (
    HAClient, HABinding, HABudget, HAHTTPTransport,
    HomeAssistantAdapter, HomeAssistantClient,
)
from service.adapters.lametric_sky_ha import LaMetricSkyHAAdapter
from service.adapters.memory import ManualClock
from fakes.ha_fake import FakeHA, ImmediateBudget
from ha_test_support import HAErrorAssertions as ErrorAssertions, call as ha_call, returned, components


def fixture(*, sky=False, hue=False, count=1, real_budget=False, verifier=None, ended=None):
    clock = ManualClock()
    entities = tuple(f"light.reference_{i}" for i in range(count))
    guard = "binary_sensor.reference_guard" if hue else None
    core = FakeHA(entities, guard)
    core.clock = clock
    budget = HABudget(clock=clock, wait=clock.advance) if real_budget else ImmediateBudget()
    client = HomeAssistantClient(HABinding(entities, True, guard, bool(guard), profile=core.profile), core,
        clock=clock, budget=budget, verify_observation=verifier, recovery_store=core.recovery_store,
        observe_recovery=core.observe_recovery, dedicated_user="reference_user")
    config = AdapterConfig("reference", "hue" if hue else "lametric-sky" if sky else "wled",
                           "home-assistant")
    kwargs = dict(clock=clock, on_foreign=lambda: ended.append(True) if ended is not None else None, hue_guard=core if hue else None)
    adapter = LaMetricSkyHAAdapter(config, ha=client, **kwargs) if sky else HomeAssistantAdapter(config, client, **kwargs)
    ha_call(adapter, 'refresh', "health")
    return adapter, client, core, clock


def frame(adapter, colour=None):
    return ColourFrame(.125, PlaySettings(), tuple(Sample(f"entity:{i}", colour or dict(hue=90, sat=100))
        for i, _ in enumerate(adapter.client.binding.entities)))


class SharedHARegressions(ErrorAssertions, unittest.TestCase):
    def test_one_protocol_json_services_and_real_client_sky_route(self):
        self.assertIs(HAClient, base.HAClient)
        for sky in (False, True):
            adapter, client, core, clock = fixture(sky=sky)
            self.assertIsInstance(client, base.HAClient)
            reply = client.request("GET", "/api/services")
            self.assertIn("hs_color", json.loads(json.dumps(reply))["turn_on"])
            self.assertTrue(adapter.capabilities().colour)
            ha_call(adapter, 'refresh', "effect-list")
            ha_call(adapter, 'play_effect', adapter.read_effects().items[0].id, PlaySettings())
            self.assertEqual(len(core.calls), 1)

    def test_non_admin_own_echo_never_foreign_even_when_payload_differs(self):
        for sky in (False, True):
            ended = []
            adapter, client, core, clock = fixture(sky=sky, ended=ended)
            self.assertFalse(core.admin)
            self.assertTrue(client.subscribe())
            self.assertEqual(core.ws_commands[0][0], "subscribe_entities")
            accepted = ha_call(adapter, 'apply_colours', frame(adapter))
            adapter.poll_events()
            self.assertEqual(adapter.read_frame()["frame"], accepted)
            self.assertEqual(ended, [])
            # Same command context, a differing optimistic attribute report.
            own = deepcopy(core._states[client.binding.entities[0]])
            own["attributes"]["hs_color"] = [91, 99]
            core.emit(state=own)
            adapter.poll_events()
            self.assertEqual(adapter.read_frame()["frame"], accepted)
            self.assertEqual(ended, [])
            # Equal values with a DIFFERENT context are still foreign intent.
            own["context"] = dict(id="foreign_reference")
            core.emit(state=own)
            adapter.poll_events()
            self.assertIsNone(adapter.read_frame()["frame"])
            self.assertEqual(ended, [True])
            self.assertEqual(len(core.calls), 1)

    def test_event_during_pending_rest_response_is_correlated_after_completion(self):
        for sky in (False, True):
            ended = []
            adapter, client, core, clock = fixture(sky=sky, ended=ended)
            client.subscribe()
            first = ha_call(adapter, 'apply_colours', frame(adapter))
            adapter.poll_events()
            def during(*args):
                adapter.poll_events()
                self.assertEqual(adapter.read_frame()["frame"], first)
            core.after = during
            accepted = ha_call(adapter, 'apply_colours', frame(adapter, dict(hue=120, sat=50)))
            adapter.poll_events()
            self.assertEqual(adapter.read_frame()["frame"], accepted)
            self.assertEqual(ended, [])

    def test_compressed_delta_context_merge_and_attribute_removal(self):
        adapter, client, core, clock = fixture()
        client.subscribe()
        accepted = ha_call(adapter, 'apply_colours', frame(adapter))
        adapter.poll_events()
        entity = client.binding.entities[0]
        sid = client._subscription
        core._wire.push(dict(type="event", id=sid, event={"c": {entity: {
            "+": {"a": {"brightness": 1}}, "-": {"a": ["hs_color"]}}}}))
        adapter.poll_events()  # preserved context still identifies our echo
        self.assertEqual(adapter.read_frame()["frame"], accepted)
        self.assertNotIn("hs_color", client._states[entity][0]["attributes"])
        core._wire.push(dict(type="event", id=sid, event={"c": {entity: {
            "+": {"c": {"id": "different_reference", "parent_id": None}}}}}))
        adapter.poll_events()
        # A partial id/parent update preserves the dedicated user association;
        # it supplies no exact dispatch attribution and cannot reconcile.
        self.assertEqual(adapter.read_frame()["frame"], accepted)
        self.assertEqual(client._states[entity][0]["context"]["user_id"], "reference_user")
        core._wire.push(dict(type="event", id=sid, event={"c": {entity: {
            "+": {"s": "off", "c": "off_reference"}}}}))
        adapter.poll_events()
        self.assertIsNone(adapter.read_frame()["frame"])

    def test_rest_foreign_observations_and_self_contexts(self):
        for sky in (False, True):
            ended = []
            adapter, client, core, clock = fixture(sky=sky, ended=ended)
            accepted = ha_call(adapter, 'apply_colours', frame(adapter))
            clock.advance(5)
            ha_call(adapter, 'refresh', "health")
            self.assertEqual(adapter.read_frame()["frame"], accepted)
            core._states[client.binding.entities[0]]["context"] = dict(id="foreign_rest")
            clock.advance(5)
            ha_call(adapter, 'refresh', "health")
            self.assertIsNone(adapter.read_frame()["frame"])
            self.assertEqual(ended, [True])

    def test_real_nested_services_hs_xy_rgb_and_ct_capabilities(self):
        for sky in (False, True):
            for modes, selector in ((["hs", "color_temp"], "hs_color"),
                                    (["xy", "color_temp"], "hs_color"),
                                    (["rgb"], "rgb_color"), (["color_temp"], "color_temp_kelvin")):
                adapter, client, core, clock = fixture(sky=sky)
                core.state(0, supported_color_modes=modes)
                clock.advance(5)
                ha_call(adapter, 'refresh', "health")
                self.assertEqual(adapter.capabilities().colour, modes != ["color_temp"])
                colour = dict(ct=370) if modes == ["color_temp"] else dict(hue=90, sat=100)
                ha_call(adapter, 'set_power', True, colour=colour) if modes == ["color_temp"] else ha_call(adapter, 'apply_colours', frame(adapter, colour))
                self.assertIn(selector, core.calls[-1].fields)
                if modes == ["color_temp"]:
                    self.assertRefused("unsupported", lambda: ha_call(adapter, 'apply_colours', frame(adapter)))

    def test_ct_clamps_to_each_reviewed_entity_range(self):
        for sky in (False, True):
            adapter, client, core, clock = fixture(sky=sky, count=2)
            core.state(0, min_color_temp_kelvin=2202, max_color_temp_kelvin=6535)
            core.state(1, min_color_temp_kelvin=3000, max_color_temp_kelvin=5000)
            clock.advance(5)
            ha_call(adapter, 'refresh', "health")
            ha_call(adapter, 'set_power', True, colour=dict(ct=500))
            self.assertEqual([c.fields["color_temp_kelvin"] for c in core.calls], [2202, 3000])
            core.calls.clear()
            ha_call(adapter, 'apply_colours', frame(adapter, dict(ct=153)))
            self.assertEqual([c.fields["color_temp_kelvin"] for c in core.calls], [6535, 5000])

    def test_connect_failure_not_sent_post_transmit_failure_uncertain(self):
        for sky in (False, True):
            for connect_failed in (True, False):
                adapter, client, core, clock = fixture(sky=sky)
                transport = HAHTTPTransport(token_file="unused")
                connection = Mock()
                connection.sock.fileno.return_value = 99999
                connection.sock.getsockopt.return_value = struct.pack("ii", 1, 0)
                if connect_failed:
                    connection.connect.side_effect = ConnectionRefusedError()
                else:
                    connection.request.side_effect = TimeoutError()
                client._io = transport
                with patch.object(transport, "_token", return_value=os.urandom(24).hex()), patch(
                        "http.client.HTTPConnection", return_value=connection):
                    word = "device-unreachable" if connect_failed else "ambiguous-command"
                    self.assertRefused(word, lambda: ha_call(adapter, 'apply_colours', frame(adapter)))
                self.assertEqual(adapter.observe().ambiguous, not connect_failed)
                self.assertEqual(returned(adapter).outcome, "not-sent" if connect_failed else "uncertain")
                if connect_failed:
                    connection.request.assert_not_called()
                    client._io = core
                    ha_call(adapter, 'refresh', "health")
                    self.assertIsNone(adapter.read_frame()["frame"])
                    ha_call(adapter, 'apply_colours', frame(adapter))
                    self.assertEqual(len(core.calls), 1)

    def test_typed_post_send_error_is_uncertain_and_budget_refusal_is_not(self):
        for sky in (False, True):
            adapter, client, core, clock = fixture(sky=sky)
            core.after = lambda *args: (_ for _ in ()).throw(AdapterError("device-unreachable"))
            self.assertRefused("ambiguous-command", lambda: ha_call(adapter, 'apply_colours', frame(adapter)))
            self.assertTrue(adapter.observe().ambiguous)
            adapter, client, core, clock = fixture(sky=sky)
            class RefusingBudget:
                def perform(self, *args, **kwargs):
                    raise AdapterError("deadline-exceeded")
            client._budget = RefusingBudget()
            self.assertRefused("deadline-exceeded", lambda: ha_call(adapter, 'apply_colours', frame(adapter)))
            self.assertFalse(adapter.observe().ambiguous)
            self.assertEqual(core.calls, [])

    def test_unknown_post_send_error_is_uncertain(self):
        for sky in (False, True):
            adapter, client, core, clock = fixture(sky=sky)
            core.after = lambda *args: (_ for _ in ()).throw(AdapterError("stale"))
            self.assertRefused("ambiguous-command", lambda: ha_call(adapter, 'apply_colours', frame(adapter)))
            self.assertTrue(adapter.observe().ambiguous)  # unknown post-send word
            self.assertEqual(returned(adapter).outcome, "uncertain")
            self.assertEqual(len(core.calls), 1)

    def test_identity_guard_alone_and_selectors_outside_intersection(self):
        for sky in (False, True):
            adapter, client, core, clock = fixture(sky=sky)
            core._states[client.binding.entities[0]]["entity_id"] = "light.unbound_reference"
            clock.advance(5)
            ha_call(adapter, 'refresh', "health")
            self.assertFalse(adapter.truth().reachable)
            self.assertRefused("device-unreachable", lambda: ha_call(adapter, 'set_power', False))
            adapter, client, core, clock = fixture(sky=sky, count=2)
            core.state(0, effect_list=["Reference", "\u202eUnsafe"])
            core.state(1, effect_list=["Reference"])
            clock.advance(5)
            ha_call(adapter, 'refresh', "effect-list")
            self.assertEqual(adapter.read_effects().reason, "size-limit")
            self.assertFalse(adapter.capabilities().effects)

    def test_real_hue_budget_uses_direct_guard_and_never_ha_guard_poll(self):
        adapter, client, core, clock = fixture(hue=True, real_budget=True)
        starts = []
        original = core.http
        def record(method, path, body, timeout):
            starts.append((method, path, clock().mono))
            return original(method, path, body, timeout)
        core.http = record
        for _ in range(2):
            ha_call(adapter, 'apply_colours', frame(adapter))
        writes = [at for method, path, at in starts if method == "POST"]
        guards = core.guard_reads
        self.assertFalse(any(path.endswith("reference_guard") for method, path, at in starts))
        self.assertEqual(len(core.calls), 2)
        self.assertGreaterEqual(writes[1] - writes[0], 1)
        self.assertGreaterEqual(len(guards), len(writes))
        self.assertTrue(all(b[2] - a[2] >= .5 for a, b in zip(starts, starts[1:])))
        self.assertTrue(all(any(0 <= at - guard <= 2 for guard in guards) for at in writes))

    def test_overlapping_refresh_skips_without_offline_or_lost_playback(self):
        for sky in (False, True):
            adapter, client, core, clock = fixture(sky=sky, real_budget=True)
            ha_call(adapter, 'apply_colours', frame(adapter))
            observed = adapter.observe()
            core.before = lambda *args: ha_call(adapter, 'refresh', "health")
            accepted = ha_call(adapter, 'apply_colours', frame(adapter))
            self.assertEqual(adapter.observe(), observed)
            self.assertEqual(adapter.read_frame()["frame"], accepted)
            self.assertEqual(adapter.truth().state, "ready")
            self.assertEqual(len(core.calls), 2)

    def test_command_during_refresh_uses_transport_permit_with_deadline(self):
        for sky in (False, True):
            adapter, client, core, clock = fixture(sky=sky, real_budget=True)
            clock.advance(5)
            entered, release, queued = threading.Event(), threading.Event(), threading.Event()
            results, failures, inflight = [], [], []
            original = core.http
            def blocking(method, path, body, timeout):
                inflight.append(method)
                self.assertEqual(len(inflight), 1)
                try:
                    if method == "GET" and not entered.is_set():
                        entered.set()
                        if not release.wait(2):
                            raise AssertionError("fixture barrier did not release")
                    return original(method, path, body, timeout)
                finally:
                    inflight.pop()
            core.http = blocking
            def refresh():
                try:
                    ha_call(adapter, 'refresh', "health")
                except Exception as exc:
                    failures.append(type(exc).__name__)
            def command():
                queued.set()
                try:
                    results.append(ha_call(adapter, 'apply_colours', frame(adapter)))
                except Exception as exc:
                    failures.append(type(exc).__name__)
            reader = threading.Thread(target=refresh)
            writer = threading.Thread(target=command)
            reader.start()
            try:
                self.assertTrue(entered.wait(2))
                writer.start()
                self.assertTrue(queued.wait(2))
            finally:
                release.set()
                reader.join(3)
                if writer.ident is not None:
                    writer.join(3)
            self.assertFalse(reader.is_alive())
            self.assertFalse(writer.is_alive())
            self.assertEqual(failures, [])
            self.assertEqual(len(results), 1)
            self.assertEqual(adapter.truth().state, "ready")
            self.assertEqual(adapter.read_frame()["frame"], results[0])
            self.assertEqual(len(core.calls), 1)

    def test_known_partial_rejection_cancels_without_uncertainty(self):
        adapter, client, core, clock = fixture(count=2)
        core.state(1, supported_color_modes=["rgb"])
        clock.advance(5)
        ha_call(adapter, 'refresh', "health")
        def reject_second(method, path, body):
            if len(core.calls) == 1:
                core.status = 400
        core.after = reject_second
        self.assertRefused("device-unreachable", lambda: ha_call(adapter, 'apply_colours', frame(adapter)))
        self.assertEqual(len(core.calls), 1)
        self.assertEqual(returned(adapter).outcome, "known-partial")
        self.assertTrue(returned(adapter).cancelled)
        self.assertFalse(adapter.observe().ambiguous)
        self.assertIsNone(adapter.read_frame()["frame"])

    def test_changed_binding_cannot_clear_old_epoch_or_dispatch(self):
        for sky in (False, True):
            adapter, client, core, clock = fixture(sky=sky, verifier=lambda epoch, states: epoch)
            adapter._quarantine()
            client.binding = HABinding(client.binding.entities, True)
            clock.advance(5)
            ha_call(adapter, 'refresh', "health")
            self.assertTrue(adapter.observe().ambiguous)
            self.assertFalse(adapter.observe().ha_bound)
            self.assertRefused("ambiguous-command", lambda: ha_call(adapter, 'set_power', False))
            self.assertEqual(core.calls, [])

    def test_local_refresh_budget_refusal_keeps_success_and_failure_markers(self):
        for sky in (False, True):
            adapter, client, core, clock = fixture(sky=sky)
            ha_call(adapter, 'refresh', "effect-list")
            accepted = ha_call(adapter, 'apply_colours', frame(adapter))
            health, effects = adapter.observe().ha_health, adapter.read_effects()
            class RefusingBudget:
                def perform(self, *args, **kwargs):
                    raise AdapterError("deadline-exceeded")
            client._budget = RefusingBudget()
            clock.advance(5)
            ha_call(adapter, 'refresh', "health")
            ha_call(adapter, 'refresh', "current")
            self.assertEqual(adapter.observe().ha_health, health)
            self.assertEqual(adapter.read_effects(), effects)
            self.assertEqual(adapter.read_frame()["frame"], accepted)
            clock.advance(26)
            self.assertFalse(adapter.truth().reachable)

    def test_pairing_ignores_sync_and_ambiguity_but_checks_authority(self):
        for sky in (False, True):
            adapter, client, core, clock = fixture(sky=sky)
            for known, external in ((True, True), (False, False)):
                adapter.update_guard(known=known, external_sync=external)
                self.assertTrue(ha_call(adapter, 'pairing_start').paired)
            adapter.update_guard(known=True, external_sync=False)
            adapter._quarantine()
            self.assertTrue(ha_call(adapter, 'pairing_start').paired)
            client.authorized = False
            self.assertRefused("needs-secret", lambda: ha_call(adapter, 'pairing_start'))
            self.assertEqual(core.calls, [])

    def test_quarantine_clears_only_with_ordered_device_evidence_for_same_epoch(self):
        for sky in (False, True):
            proof = [False]
            seen = []
            def verify(epoch, states):
                seen.append((epoch, deepcopy(states)))
                # Reviewed fixture integration proves completion and device origin;
                # optimistic HA contexts alone deliberately fail this predicate.
                return epoch if proof[0] and all(s[0]["context"].get("id", "").startswith("device_")
                    for s in states.values()) else None
            adapter, client, core, clock = fixture(sky=sky, verifier=verify, count=2)
            core.after = lambda *args: (_ for _ in ()).throw(TimeoutError())
            self.assertRefused("ambiguous-command", lambda: ha_call(adapter, 'apply_colours', frame(adapter)))
            epoch = returned(adapter).quarantine_epoch
            self.assertTrue(returned(adapter).cancelled)
            core.after = None
            clock.advance(5)
            ha_call(adapter, 'refresh', "health")
            self.assertTrue(adapter.observe().ambiguous)  # newer optimistic state is insufficient
            self.assertRefused("ambiguous-command", lambda: ha_call(adapter, 'set_power', False))
            for entity in client.binding.entities:
                core._states[entity]["context"] = dict(id="device_reference")
            proof[0] = True
            clock.advance(5)
            ha_call(adapter, 'refresh', "current")  # recovery works while offline/playback stopped
            self.assertFalse(adapter.observe().ambiguous)
            self.assertIsNone(adapter.read_frame()["frame"])
            self.assertEqual(adapter.truth().state, "ready")
            self.assertEqual(len(core.calls), 1)  # no retry/repaint/recovery-off
            self.assertEqual(seen[-1][0], epoch)
            # A proof completing for an old epoch cannot clear a newer one.
            adapter._quarantine()
            def old(epoch, states):
                adapter._quarantine()
                return epoch
            client._verify_observation = old
            clock.advance(5)
            ha_call(adapter, 'refresh', "health")
            self.assertTrue(adapter.observe().ambiguous)
            self.assertEqual(adapter.snapshot().quarantine.epoch, epoch + 2)


if __name__ == "__main__":
    unittest.main()
