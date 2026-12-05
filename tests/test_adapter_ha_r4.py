"""Reviewed HA profiles and abort regressions; synthetic peers only."""

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import errno
import http.client
import json
import os
from pathlib import Path
import selectors
import socket
import ssl
import struct
import threading
import unittest
from unittest.mock import patch

from service.adapters.base import AdapterConfig, AdapterError, PlaySettings
from service.adapters.ha_profiles import HARecoveryProfile, reviewed_profile
from service.adapters.ha_recovery import HADeviceEvidence
from service.adapters.home_assistant import (
    HABinding, HAHTTPTransport, HARequestError, HTTPReply, HomeAssistantAdapter,
    HomeAssistantClient, _AbortableSSLSocket, _Exchange, _changed_states,
)
from service.adapters.lametric_sky_ha import LaMetricSkyHAAdapter
from fakes.ha_fake import FakeHAServer, MemoryRecoveryStore
from test_adapter_ha_shared import fixture, frame
from test_adapter_ha_recovery import uncertain
from ha_test_support import HAErrorAssertions as ErrorAssertions, call as ha_call, returned, components, bounded_abort_tests, dispatch_batch


def profiled(integration="nanoleaf", count=1, real_budget=False):
    _, old, core, clock = fixture(count=count, real_budget=real_budget)
    profile = reviewed_profile(integration)
    if profile is None:
        raise AssertionError("shipped profile missing")
    core.profile = profile
    original = core.http
    core.ha_offset = 1000000000  # deliberately unrelated to local wall/mono
    core.omit_date = False
    core.reported = None
    def http(method, path, body, timeout):
        reply = original(method, path, body, timeout)
        if method == "GET":
            date = int(clock().wall + core.ha_offset)
            value = deepcopy(reply.value)
            if path.startswith("/api/states/"):
                value["last_reported"] = (core.reported if core.reported is not None else
                    datetime.fromtimestamp(date, timezone.utc).isoformat())
            return replace(reply, value=value, ha_date=None if core.omit_date else date)
        return reply
    core.http = http
    client = HomeAssistantClient(replace(old.binding, profile=profile), core, clock=clock,
        budget=old._budget, recovery_store=MemoryRecoveryStore(), dedicated_user="reference_user")
    config = AdapterConfig("reference", integration, "home-assistant")
    if integration == "hue":
        # A direct read-only guard, independent of HA entity state.
        core._guard = "binary_sensor.reference_guard"
        core._states[core._guard] = dict(state="off", attributes={})
        core.direct_reads = []
        core.direct_states = deepcopy({e: core._states[e] for e in client.binding.entities})
        def direct_read(**kwargs):
            core.direct_reads.append((clock().mono, kwargs["after"]))
            return HADeviceEvidence(kwargs["epoch"], kwargs["binding"], kwargs["profile"].version,
                clock(), clock(), deepcopy(core.direct_states))
        core.read_light_state = direct_read
    adapter = HomeAssistantAdapter(config, client, clock=clock,
        hue_guard=core if integration == "hue" else None)
    ha_call(adapter, 'refresh', "health")
    return adapter, client, core, clock


def anchor(adapter, client, core, clock):
    if client.binding.profile.observation_rule == "continuous-events":
        if not client.subscribe():
            raise AssertionError("filtered subscription failed")
    uncertain(adapter, client, core, clock, done=True)
    clock.advance(client.binding.profile.window)
    ha_call(adapter, 'refresh', "health")
    if client._recovery_anchor is None:
        raise AssertionError("HA-clock anchor not obtained")
    return client._recovery_anchor[1]


class ProfileTests(ErrorAssertions, unittest.TestCase):
    def test_invalid_user_format_at_construction_cannot_bind(self):
        for user in ("", "bad user!", "x" * 129, "user\n", "é"):
            adapter, old, core, clock = fixture()
            client = HomeAssistantClient(old.binding, core, clock=clock, budget=old._budget,
                recovery_store=MemoryRecoveryStore(), observe_recovery=core.observe_recovery,
                dedicated_user=user)
            other = HomeAssistantAdapter(adapter.config, client, clock=clock)
            self.assertRefused("ha-unbound", client.validate_selection)
            self.assertEqual(other.truth().connection["blocked"], "ha-unbound")
            self.assertRefused("ha-unbound", lambda: ha_call(other, 'set_power', False))
            self.assertEqual(core.calls, [])

    def test_replacing_valid_user_cannot_reuse_bound_pending_journal(self):
        adapter, client, core, clock = fixture()
        uncertain(adapter, client, core, clock, done=True)
        saved = deepcopy(core.recovery_store.value)
        replacement = HomeAssistantClient(client.binding, core, clock=clock, budget=client._budget,
            recovery_store=core.recovery_store, observe_recovery=core.observe_recovery,
            dedicated_user="replacement_user")
        self.assertNotEqual(replacement.binding_signature, client.binding_signature)
        self.assertTrue(replacement.recovery.failed)
        self.assertRefused("ha-unbound", replacement.validate_selection)
        self.assertEqual(core.recovery_store.value, saved)

    def test_sky_ha_pairing_words_and_explicit_fallback_follow_section_8(self):
        adapter, client, core, clock = fixture()
        config = AdapterConfig("sky", "lametric-sky", "home-assistant")
        sky = LaMetricSkyHAAdapter(config, ha=client, clock=clock)
        ha_call(sky, 'refresh', "health")
        self.assertTrue(ha_call(sky, 'pairing_start').paired)
        client.authorized = False
        self.assertRefused("needs-secret", lambda: ha_call(sky, 'pairing_start'))
        self.assertFalse(sky.pairing_status())
        client.authorized = True
        unbound = HomeAssistantClient(HABinding(profile=reviewed_profile("wled")), core,
            clock=clock, budget=client._budget, recovery_store=MemoryRecoveryStore(),
            dedicated_user="reference_user")
        missing = LaMetricSkyHAAdapter(config, ha=unbound, clock=clock)
        self.assertRefused("ha-unbound", lambda: ha_call(missing, 'pairing_start'))
        self.assertRefused("unsupported", lambda: LaMetricSkyHAAdapter(
            replace(config, mode="direct", fallback=True), ha=client, clock=clock))
        fallback = LaMetricSkyHAAdapter(replace(config, mode="direct", fallback=True),
            ha=client, selected_fallback=True, clock=clock)
        ha_call(fallback, 'refresh', "health")
        self.assertEqual(fallback.observe().selected, "home-assistant")
        self.assertTrue(ha_call(fallback, 'pairing_start').paired)
        self.assertFalse(fallback.observe().direct_paired)
        self.assertEqual(core.calls, [])

    def test_hue_reads_direct_bridge_after_s_without_ha_anchor_or_continuity(self):
        adapter, client, core, clock = profiled("hue", count=4, real_budget=True)
        uncertain(adapter, client, core, clock, done=True)
        client.drain_replies()
        closed = max(client._closed_dispatches.values())
        reads = list(core.reads)
        clock.advance(closed + client.binding.profile.window - clock().mono - .001)
        ha_call(adapter, 'refresh', "health")
        self.assertEqual(core.direct_reads, [])
        self.assertTrue(adapter.observe().ambiguous)
        clock.advance(.001)
        ha_call(adapter, 'refresh', "health")
        self.assertFalse(adapter.observe().ambiguous)
        self.assertEqual(core.reads, reads)  # no HA evidence or anchor GETs
        self.assertFalse(client.stream_healthy)
        self.assertIsNone(client._recovery_anchor)
        self.assertEqual(core.direct_reads, [(clock().mono, closed + client.binding.profile.window)])
        self.assertEqual(client.clearance_mode, "cleared by relaxation")
        self.assertIsNone(adapter.read_frame()["frame"])
        self.assertEqual(len(core.calls), 1)

    def test_hue_unpaired_provider_keeps_recoverable_quarantine_until_repaired(self):
        adapter, client, core, clock = profiled("hue")
        client.subscribe()
        uncertain(adapter, client, core, clock, done=True)
        provider = client._hue_recovery
        def unpaired(**kwargs): raise AdapterError("needs-secret")
        client._hue_recovery = unpaired
        client._observe_recovery = core.read_light_state
        clock.advance(client.binding.profile.window + 50000)
        ha_call(adapter, 'refresh', "health")
        self.assertTrue(adapter.observe().ambiguous)
        self.assertIsNone(client._recovery_anchor)
        adapter._guard_read(clock().mono + 2, lambda: True)
        self.assertEqual(adapter.truth().connection["blocked"], "ambiguous-command")
        client._hue_recovery = provider
        ha_call(adapter, 'refresh', "health")
        self.assertFalse(adapter.observe().ambiguous)
        self.assertEqual(len(core.calls), 1)

    def test_missing_hue_direct_guard_keeps_quarantine_and_shared_truth_precedence(self):
        adapter, client, core, clock = profiled("hue")
        uncertain(adapter, client, core, clock, done=True)
        adapter._hue_guard = None
        client._hue_recovery = None
        clock.advance(client.binding.profile.window + 50000)
        ha_call(adapter, 'refresh', "health")
        self.assertTrue(adapter.observe().ambiguous)
        self.assertEqual(adapter.truth().connection["blocked"], "sync-unknown")
        self.assertRefused("sync-unknown", lambda: ha_call(adapter, 'set_power', False))
        self.assertEqual(len(core.calls), 1)

    def test_hue_direct_evidence_fields_and_start_are_validated(self):
        for invalid in ("early", "incomplete", "cached", "assumed", "restored", "epoch"):
            adapter, client, core, clock = profiled("hue", count=2)
            uncertain(adapter, client, core, clock, done=True)
            original = core.read_light_state
            def direct(**kwargs):
                result = original(**kwargs)
                if invalid == "early": return replace(result, started=replace(clock(), mono=kwargs["after"] - 1))
                if invalid == "cached": return replace(result, cached=True)
                if invalid == "epoch": return replace(result, epoch=result.epoch + 1)
                states = deepcopy(result.states)
                if invalid == "incomplete": states.pop(client.binding.entities[-1])
                if invalid == "assumed": states[client.binding.entities[0]]["attributes"]["assumed_state"] = True
                if invalid == "restored": states[client.binding.entities[0]]["attributes"]["restored"] = True
                return replace(result, states=states)
            client._hue_recovery = direct
            clock.advance(client.binding.profile.window)
            ha_call(adapter, 'refresh', "health")
            self.assertTrue(adapter.observe().ambiguous)

    def test_hue_late_write_monitor_uses_same_direct_bridge_observer(self):
        adapter, client, core, clock = profiled("hue")
        uncertain(adapter, client, core, clock, done=True)
        entity = client.binding.entities[0]
        core.direct_states[entity]["state"] = "off"
        clock.advance(client.binding.profile.window)
        ha_call(adapter, 'refresh', "health")
        self.assertFalse(adapter.observe().ambiguous)
        core.direct_states[entity] = deepcopy(core._states[entity])
        clock.advance(5)
        ha_call(adapter, 'refresh', "health")
        self.assertTrue(adapter.observe().ambiguous)
        self.assertEqual(client.recovery.value["backoff"]["k"], 1)
        self.assertEqual(len(core.calls), 1)

    def test_recovery_window_uses_max_recorded_transition_including_restart(self):
        for integration in ("hue", "nanoleaf", "wled"):
            for transition in (0, 2, 123, 3600):
                adapter, client, core, clock = profiled(integration)
                profile = client.binding.profile
                for key, t in (("first", 0), ("longest", transition), ("last", min(transition, 2))):
                    body = dict(entity_id=list(client.binding.entities))
                    if t: body["transition"] = t
                    client.recovery.mark(key, "turn_off", body)
                epoch = client.recovery.quarantine()
                restarted = HomeAssistantClient(client.binding, core, clock=clock, budget=client._budget,
                    recovery_store=client.recovery._store, dedicated_user="reference_user")
                # The predicate is observed directly so no guard/HA read delays
                # can hide an erroneously fixed or missing transition term.
                seen = []
                restarted._device_evidence = lambda e, after, d, current: seen.append(after)
                if profile.observation_rule == "continuous-events": restarted.subscribe()
                allowance = (profile.admission_seconds + profile.attempts * profile.attempt_seconds
                    + profile.backoff_seconds + 60 + transition + profile.device_seconds)
                expected = ((2 * allowance + 9) // 10) * 10
                self.assertEqual(profile.window_for(transition), expected)
                clock.advance(expected - .001)
                restarted.relaxed_observation(epoch, deadline=clock().mono + 10, is_current=lambda: True)
                self.assertEqual(seen, [])
                clock.advance(.001)
                restarted.relaxed_observation(epoch, deadline=clock().mono + 10, is_current=lambda: True)
                self.assertEqual(seen, [expected])

    def test_request_anchor_and_entity_dates_remain_local_when_another_read_finishes(self):
        adapter, client, core, clock = profiled()
        uncertain(adapter, client, core, clock, done=True)
        clock.advance(client.binding.profile.window)
        # A concurrent/reentrant caller completes after the evidence request
        # returns. Old shared _last_http_date accepted the foreign Date.
        public_request = client.request
        private_request = getattr(client, "_request", public_request)
        def overlapped(*args, **kwargs):
            result = private_request(*args, **kwargs)
            offset = core.ha_offset
            core.ha_offset += 100000
            public_request("GET", "/api/services")
            core.ha_offset = offset
            return result
        target = "_request" if hasattr(client, "_request") else "request"
        # Concurrent read bypasses the wrapper, preserving the original method.
        public_request = lambda *a, **k: private_request(*a, **k)
        with patch.object(client, target, side_effect=overlapped):
            ha_call(adapter, 'refresh', "health")
            self.assertEqual(client._recovery_anchor[1], int(clock().wall + core.ha_offset))
            clock.advance(client.binding.profile.fetch_seconds + 2)
            # Evidence reply's old Date must not be replaced by the future Date
            # of the other request, which would otherwise let it qualify.
            original_http = core.http
            def old_date(*args):
                reply = original_http(*args)
                return replace(reply, ha_date=client._recovery_anchor[1]) if args[1].startswith("/api/states/") else reply
            core.http = old_date
            ha_call(adapter, 'refresh', "health")
            self.assertTrue(adapter.observe().ambiguous)

    def test_profile_observer_itself_rechecks_continuity_after_evidence_reads(self):
        adapter, client, core, clock = profiled("wled")
        anchor(adapter, client, core, clock)
        clock.advance(client.binding.profile.fetch_seconds + 2)
        client._recovery_event_drain = client.disconnect
        epoch = client.recovery.value["epoch"]
        self.assertIsNone(client._profile_observation(epoch=epoch, binding=client.binding_signature,
            profile=client.binding.profile, after=client._recovery_anchor[0][3],
            deadline=clock().mono + 10, is_current=lambda: True))

    def test_own_event_overflow_resets_stream_without_foreign_or_playback_cancellation(self):
        adapter, client, core, clock = profiled("wled")
        ended = []
        adapter._on_foreign = lambda: ended.append(True)
        client.subscribe()
        receipt = ha_call(adapter, 'apply_colours', frame(adapter))
        state = deepcopy(core._states[client.binding.entities[0]])
        for _ in range(200): core.emit(state=state)
        ha_call(adapter, 'refresh', "health")
        self.assertFalse(client.stream_healthy)
        self.assertIsNone(client._continuous_since)
        self.assertEqual(adapter.read_frame()["frame"], receipt)
        self.assertEqual(ended, [])
        self.assertEqual(len(core.calls), 1)

    def test_pending_event_buffer_coalesces_by_entity_without_losing_other_entity(self):
        adapter, client, core, clock = profiled("wled", count=2)
        client.subscribe()
        client._pending = 1
        first = deepcopy(core._states[client.binding.entities[0]])
        core.emit(state=first)
        client.poll_events()
        for value in range(200):
            second = deepcopy(core._states[client.binding.entities[1]])
            second["attributes"]["brightness"] = value
            core.emit(entity=client.binding.entities[1], state=second)
            client.poll_events()
        self.assertEqual(len(client._buffered), 2)
        client._pending = 0
        changes = client.poll_events()
        self.assertEqual(set(changes), set(client.binding.entities))
        self.assertEqual(changes[client.binding.entities[1]][0]["attributes"]["brightness"], 199)

    def test_exact_profiles_are_eligible_uncapped_and_match_review_arithmetic(self):
        review = json.loads(Path("docs/ha-integration-profiles.json").read_text())
        self.assertEqual(set(review["integrations"]), {"hue", "nanoleaf", "wled"})
        for integration, seconds in (("hue", 15420), ("nanoleaf", 520), ("wled", 300)):
            profile = reviewed_profile(integration)
            self.assertIsInstance(profile, HARecoveryProfile)
            self.assertTrue(profile.eligible)
            self.assertEqual(profile.window, seconds)
            self.assertEqual(profile.window, review["integrations"][integration]["S_seconds"])
            self.assertEqual(profile.commissioning_review, seconds > 300)
            self.assertEqual(profile.fetch_seconds, {"hue": 0, "nanoleaf": 80, "wled": 10}[integration])
            row = review["integrations"][integration]
            self.assertEqual(set(row["state_sources"]), {"poll", "push", "resync", "optimistic_or_cache"})
            self.assertTrue(all(source["functions"] for source in row["sources"]))
        for name in ("lametric", "mqtt", "unknown"):
            self.assertIsNone(reviewed_profile(name))

    def test_no_external_observer_needed_for_reviewed_profiles(self):
        for integration in ("hue", "nanoleaf", "wled"):
            adapter, client, core, clock = profiled(integration)
            client.validate_selection()
            self.assertTrue(adapter.observe().ha_bound)
            self.assertEqual(adapter.truth().state, "ready")
            self.assertEqual(core.calls, [])

    def test_no_sky_entity_is_unbound_without_light_platform_claim(self):
        _, client, core, clock = fixture()
        missing = HomeAssistantClient(HABinding(profile=reviewed_profile("wled")), core,
            clock=clock, budget=client._budget, recovery_store=MemoryRecoveryStore(),
            dedicated_user="reference_user")
        sky = LaMetricSkyHAAdapter(AdapterConfig("sky", "lametric-sky", "home-assistant"), ha=missing, clock=clock)
        self.assertEqual(sky.truth().connection["blocked"], "ha-unbound")
        self.assertRefused("ha-unbound", lambda: ha_call(sky, 'set_power', False))
        self.assertEqual(core.calls, [])

    def test_dedicated_user_required_at_selection_truth_and_dispatch(self):
        for user in (None, "", 42, "invalid user", "replacement_user"):
            adapter, client, core, clock = fixture()
            client.dedicated_user = user
            self.assertRefused("ha-unbound", client.validate_selection)
            self.assertEqual(adapter.truth().connection["blocked"], "ha-unbound")
            self.assertRefused("ha-unbound", lambda: ha_call(adapter, 'set_power', False))
            self.assertRefused("ha-unbound", lambda: client.request("POST", "/api/services/light/turn_off",
                dict(entity_id=list(client.binding.entities))))
            self.assertEqual(core.calls, [])

    def test_full_s_has_safety_factor_and_rounds_up_without_cap(self):
        _, client, core, clock = fixture()
        profile = replace(client.binding.profile, admission_seconds=250, attempts=25,
                          attempt_seconds=300, backoff_seconds=81, deferred_seconds=60, device_seconds=5)
        self.assertEqual(profile.window, 15800)

    def test_missing_user_at_construction_is_unbound_even_with_old_journal(self):
        adapter, client, core, clock = fixture()
        uncertain(adapter, client, core, clock)
        before = deepcopy(core.recovery_store.value)
        missing = HomeAssistantClient(client.binding, core, clock=clock, budget=client._budget,
            recovery_store=core.recovery_store, observe_recovery=core.observe_recovery)
        other = HomeAssistantAdapter(adapter.config, missing, clock=clock)
        self.assertEqual(other.truth().connection["blocked"], "ha-unbound")
        self.assertRefused("ha-unbound", missing.validate_selection)
        self.assertRefused("ha-unbound", lambda: ha_call(other, 'set_power', False))
        self.assertEqual(core.recovery_store.value, before)

    def test_attested_restart_waits_new_window_then_recovers(self):
        adapter, client, core, clock = fixture()
        uncertain(adapter, client, core, clock)
        # A fresh process clock may be lower than the original process clock.
        clock.mono = 0
        restarted = HomeAssistantClient(client.binding, core, clock=clock, budget=client._budget,
            recovery_store=core.recovery_store, observe_recovery=core.observe_recovery,
            dedicated_user="reference_user")
        other = HomeAssistantAdapter(adapter.config, restarted, clock=clock)
        core.qualifying_reports = True
        ha_call(other, 'refresh', "health")
        self.assertTrue(other.observe().ambiguous)
        clock.advance(client.binding.profile.window)
        ha_call(other, 'refresh', "health")
        self.assertFalse(other.observe().ambiguous)
        self.assertIsNone(other.read_frame()["frame"])
        self.assertEqual(len(core.calls), 1)

    def test_null_or_absent_effect_list_refuses_cached_effect_without_type_error(self):
        for absent in (False, True):
            adapter, client, core, clock = fixture()
            ha_call(adapter, 'refresh', "effect-list")
            effect = adapter.read_effects().items[0].id
            attrs = client._states[client.binding.entities[0]][0]["attributes"]
            if absent:
                attrs.pop("effect_list")
            else:
                attrs["effect_list"] = None
            self.assertRefused("unsupported", lambda: ha_call(adapter, 'play_effect', effect, PlaySettings()))
            self.assertEqual(core.calls, [])
            self.assertFalse(adapter.observe().ambiguous)

    def test_anchor_uses_ha_date_only_after_full_s_and_fetch_margin(self):
        adapter, client, core, clock = profiled(count=2)
        uncertain(adapter, client, core, clock, done=True)
        before = list(core.reads)
        clock.advance(client.binding.profile.window - .001)
        ha_call(adapter, 'refresh', "health")
        self.assertEqual(core.reads, before)
        self.assertIsNone(client._recovery_anchor)
        clock.advance(.001)
        ha_call(adapter, 'refresh', "health")
        a = client._recovery_anchor[1]
        self.assertEqual(a, int(clock().wall + core.ha_offset))
        self.assertTrue(adapter.observe().ambiguous)
        clock.advance(client.binding.profile.fetch_seconds + .999)
        before = list(core.reads)
        ha_call(adapter, 'refresh', "health")
        self.assertEqual(core.reads, before)
        clock.advance(1.001)  # integer HA report reaches A+1+F
        ha_call(adapter, 'refresh', "health")
        self.assertFalse(adapter.observe().ambiguous)
        self.assertEqual(client.clearance_mode, "cleared by relaxation")
        self.assertIsNone(adapter.read_frame()["frame"])
        self.assertEqual(len(core.calls), 1)

    def test_missing_date_never_creates_anchor(self):
        adapter, client, core, clock = profiled()
        core.omit_date = True
        uncertain(adapter, client, core, clock, done=True)
        clock.advance(client.binding.profile.window + 100)
        ha_call(adapter, 'refresh', "health")
        self.assertIsNone(client._recovery_anchor)
        self.assertTrue(adapter.observe().ambiguous)

    def test_old_missing_report_or_updated_only_never_qualifies_poll(self):
        for report in ("2000-01-01T00:00:00+00:00", "", "bad", "2026-01-01T00:00:00"):
            adapter, client, core, clock = profiled()
            anchor(adapter, client, core, clock)
            core.reported = report
            clock.advance(client.binding.profile.fetch_seconds + 2)
            ha_call(adapter, 'refresh', "health")
            self.assertTrue(adapter.observe().ambiguous)
            self.assertEqual(len(core.calls), 1)

    def test_last_updated_cannot_replace_missing_last_reported(self):
        adapter, client, core, clock = profiled()
        anchor(adapter, client, core, clock)
        original = core.http
        def missing(*args):
            reply = original(*args)
            if args[1].startswith("/api/states/"):
                reply.value["last_updated"] = reply.value.pop("last_reported")
            return reply
        core.http = missing
        clock.advance(client.binding.profile.fetch_seconds + 2)
        ha_call(adapter, 'refresh', "health")
        self.assertTrue(adapter.observe().ambiguous)

    def test_one_old_entity_report_blocks_full_binding(self):
        adapter, client, core, clock = profiled(count=2)
        anchor(adapter, client, core, clock)
        original = core.http
        def stale(*args):
            reply = original(*args)
            if args[1] == "/api/states/" + client.binding.entities[1]:
                reply.value["last_reported"] = "2000-01-01T00:00:00+00:00"
            return reply
        core.http = stale
        clock.advance(client.binding.profile.fetch_seconds + 2)
        ha_call(adapter, 'refresh', "health")
        self.assertTrue(adapter.observe().ambiguous)

    def test_ha_clock_backward_or_future_report_refuses_evidence(self):
        for future in (False, True):
            adapter, client, core, clock = profiled("wled")
            anchor(adapter, client, core, clock)
            clock.advance(client.binding.profile.fetch_seconds + 2)
            if future:
                core.reported = "2099-01-01T00:00:00+00:00"
            else:
                core.ha_offset -= 1000
            ha_call(adapter, 'refresh', "health")
            self.assertTrue(adapter.observe().ambiguous)

    def test_every_entity_must_pass_timestamp_and_full_evidence(self):
        for attrs in ({"assumed_state": True}, {"restored": False}, {"restored": True},
                      {"brightness": None}, {"effect": 42}, {"color_mode": None}, {"hs_color": None}):
            with self.subTest(attrs=attrs):
                adapter, client, core, clock = profiled(count=2)
                anchor(adapter, client, core, clock)
                core.state(1, **attrs)
                clock.advance(client.binding.profile.fetch_seconds + 2)
                ha_call(adapter, 'refresh', "health")
                self.assertTrue(adapter.observe().ambiguous)
                self.assertEqual(len(core.calls), 1)

    def test_assumed_state_rejected_even_by_attested_observer(self):
        adapter, client, core, clock = fixture()
        uncertain(adapter, client, core, clock, done=True)
        core.qualifying_reports = True
        core.state(0, assumed_state=True)
        clock.advance(client.binding.profile.window)
        ha_call(adapter, 'refresh', "health")
        self.assertTrue(adapter.observe().ambiguous)

    def test_push_continuity_allows_quiet_state_without_claiming_fresh_report(self):
        for integration in ("wled",):
            adapter, client, core, clock = profiled(integration)
            core.reported = "2000-01-01T00:00:00+00:00"
            anchor(adapter, client, core, clock)
            clock.advance(client.binding.profile.fetch_seconds + 2)
            ha_call(adapter, 'refresh', "health")
            self.assertFalse(adapter.observe().ambiguous)
            self.assertIsNone(adapter.read_frame()["frame"])
            self.assertEqual(len(core.calls), 1)

    def test_push_disconnect_or_unavailability_restarts_full_window(self):
        for unavailable in (False, True):
            adapter, client, core, clock = profiled("wled")
            anchor(adapter, client, core, clock)
            clock.advance(10)
            if unavailable:
                state = deepcopy(core._states[client.binding.entities[0]])
                state["state"] = "unavailable"
                core.emit(state=state)
            else:
                client.disconnect()
            ha_call(adapter, 'refresh', "health")
            self.assertIsNone(client._recovery_anchor)
            self.assertTrue(adapter.observe().ambiguous)
            clock.advance(client.binding.profile.window - 1)
            ha_call(adapter, 'refresh', "health")
            self.assertIsNone(client._recovery_anchor)
            clock.advance(1)
            ha_call(adapter, 'refresh', "health")
            self.assertIsNotNone(client._recovery_anchor)

    def test_pong_before_unavailable_or_loss_during_read_cannot_hide_gap(self):
        for during in (False, True):
            adapter, client, core, clock = profiled("wled")
            anchor(adapter, client, core, clock)
            clock.advance(client.binding.profile.fetch_seconds + 2)
            def gap():
                core._wire.push(dict(type="pong", id=100))
                state = deepcopy(core._states[client.binding.entities[0]])
                state["state"] = "unavailable"
                core.emit(state=state)
            if during:
                original = core.http
                def read(*args):
                    reply = original(*args)
                    if args[1].startswith("/api/states/"):
                        gap()
                    return reply
                core.http = read
            else:
                gap()
            ha_call(adapter, 'refresh', "health")
            self.assertTrue(adapter.observe().ambiguous)

    def test_recovery_with_real_shared_budget_and_four_bound_entities(self):
        for integration in ("nanoleaf", "wled"):
            adapter, client, core, clock = profiled(integration, count=4, real_budget=True)
            anchor(adapter, client, core, clock)
            clock.advance(client.binding.profile.fetch_seconds + 2)
            ha_call(adapter, 'refresh', "health")
            self.assertFalse(adapter.observe().ambiguous)
            self.assertEqual(len(core.calls), 1)
            self.assertIsNone(adapter.read_frame()["frame"])

    def test_process_start_bounds_old_closure_then_new_s_and_evidence_clear(self):
        for integration in ("nanoleaf", "wled"):
            adapter, client, core, clock = profiled(integration)
            uncertain(adapter, client, core, clock)
            clock.advance(50000)
            restarted = HomeAssistantClient(client.binding, core, clock=clock, budget=client._budget,
                recovery_store=client.recovery._store, dedicated_user="reference_user")
            other = HomeAssistantAdapter(adapter.config, restarted, clock=clock)
            ha_call(other, 'refresh', "health")
            self.assertTrue(other.observe().ambiguous)
            self.assertTrue(all(t == clock().mono for t in restarted._closed_dispatches.values()))
            clock.advance(client.binding.profile.window)
            ha_call(other, 'refresh', "health")
            self.assertTrue(other.observe().ambiguous)
            clock.advance(client.binding.profile.fetch_seconds + 2)
            ha_call(other, 'refresh', "health")
            self.assertFalse(other.observe().ambiguous)
            self.assertIsNone(other.read_frame()["frame"])
            self.assertEqual(len(core.calls), 1)

    def test_profile_detector_requarantines_backs_off_and_persists(self):
        adapter, client, core, clock = profiled()
        anchor(adapter, client, core, clock)
        core.availability(0, "off")
        clock.advance(client.binding.profile.fetch_seconds + 2)
        ha_call(adapter, 'refresh', "health")
        self.assertFalse(adapter.observe().ambiguous)
        core.availability(0, "on")
        clock.advance(5)
        ha_call(adapter, 'refresh', "health")
        self.assertTrue(adapter.observe().ambiguous)
        self.assertEqual(client.recovery.value["backoff"]["k"], 1)
        restarted = HomeAssistantClient(client.binding, core, clock=clock, budget=client._budget,
            recovery_store=client.recovery._store, dedicated_user="reference_user")
        other = HomeAssistantAdapter(adapter.config, restarted, clock=clock)
        clock.advance(client.binding.profile.window + 1000)
        ha_call(other, 'refresh', "health")
        self.assertTrue(other.observe().ambiguous)
        self.assertEqual(restarted.recovery.value["backoff"]["k"], 1)
        clock.advance(client.binding.profile.fetch_seconds + 2)
        ha_call(other, 'refresh', "health")
        self.assertFalse(other.observe().ambiguous)
        self.assertEqual(len(core.calls), 1)

    def test_context_never_grants_provenance(self):
        adapter, client, core, clock = profiled()
        anchor(adapter, client, core, clock)
        core.reported = "2000-01-01T00:00:00+00:00"
        core._states[client.binding.entities[0]]["context"] = dict(id="own", user_id="reference_user")
        clock.advance(client.binding.profile.fetch_seconds + 2)
        ha_call(adapter, 'refresh', "health")
        self.assertTrue(adapter.observe().ambiguous)

    def test_long_and_large_derived_entries_accept_with_raw_limit(self):
        adapter, client, core, clock = fixture()
        original = core.http
        def derived(method, path, body, timeout):
            reply = original(method, path, body, timeout)
            if method == "POST":
                return HTTPReply(200, reply.value + [dict(entity_id="light." + "x"*249,
                    state="on", attributes=dict(reference="x"*200000))])
            return reply
        core.http = derived
        ha_call(adapter, 'apply_colours', frame(adapter))
        self.assertEqual(returned(adapter).outcome, "accepted")
        self.assertFalse(adapter.observe().ambiguous)
        for entity, size in (("light." + "x"*250, 1), ("light.reference", 1048576)):
            self.assertRefused("ambiguous-command", lambda: _changed_states(
                [dict(entity_id=entity, state="on", attributes=dict(reference="x"*size))], ()))

    def test_stop_cancels_frame_before_guard_or_permit(self):
        for guard in (False, True):
            adapter, client, core, clock = fixture(hue=guard)
            ha_call(adapter, 'apply_colours', frame(adapter))
            checked = []
            def refuse(*args, **kwargs):
                checked.append(True)
                self.assertIsNone(adapter.read_frame()["frame"])
                raise AdapterError("sync-unknown" if guard else "deadline-exceeded")
            if guard:
                adapter._hue_guard.read_guard = refuse
            else:
                adapter._command = type("Permit", (), {"acquire": refuse})()
            self.assertRefused("sync-unknown" if guard else "deadline-exceeded", lambda: ha_call(adapter, 'set_power', False))
            self.assertEqual(checked, [True])
            self.assertEqual(len(core.calls), 1)

    def test_earlier_off_in_history_cannot_mask_off_during_on_run(self):
        adapter, client, core, clock = fixture()
        ha_call(adapter, 'set_power', False)
        ha_call(adapter, 'apply_colours', frame(adapter))
        state = deepcopy(core._states[client.binding.entities[0]])
        state["state"] = "off"
        state["context"] = dict(id="associated", user_id="reference_user")
        adapter._consume_states({client.binding.entities[0]: (state, clock())}, event=True)
        self.assertIsNone(adapter.read_frame()["frame"])
        self.assertEqual(len(core.calls), 2)


@bounded_abort_tests
class AbortTests(ErrorAssertions, unittest.TestCase):
    def test_closure_tracks_socket_object_even_if_old_fd_is_reused(self):
        sock, peer = socket.socketpair()
        self.addCleanup(peer.close)
        exchange = _Exchange()
        exchange.sock, exchange.socket_descriptor = sock, sock.fileno()
        exchange.linger_verified = True
        old_fd = sock.fileno()
        close = sock.close
        reused = []
        class Socket:
            @property
            def _io_refs(self): return sock._io_refs
            def fileno(self): return sock.fileno()
            def close(self):
                close()
                descriptor = os.open(os.devnull, os.O_RDONLY)
                if descriptor != old_fd:
                    os.dup2(descriptor, old_fd)
                    os.close(descriptor)
                reused.append(old_fd)
        exchange.sock = Socket()
        try:
            exchange._close()
            os.fstat(old_fd)  # demonstrably open again, but owned elsewhere
            self.assertTrue(exchange.closed_verified)
        finally:
            for descriptor in reused: os.close(descriptor)

    def test_open_makefile_prevents_closure_evidence_until_it_closes(self):
        sock, peer = socket.socketpair()
        self.addCleanup(peer.close)
        stream = sock.makefile("rb")
        self.addCleanup(stream.close)
        exchange = _Exchange()
        exchange.sock, exchange.socket_descriptor = sock, sock.fileno()
        exchange.linger_verified = True
        exchange._close()
        self.assertFalse(exchange.closed_verified)
        stream.close()
        exchange._close()
        self.assertTrue(exchange.closed_verified)

    def test_production_get_retains_only_parsed_ha_date(self):
        with FakeHAServer(socketpairs=True) as server:
            with patch("socket.create_connection", side_effect=server.connect):
                reply = server.transport().http("GET", "/api/", None, 3)
        self.assertEqual(reply.status, 200)
        self.assertIsInstance(reply.ha_date, float)
        self.assertNotIn("Date", repr(reply.value))

    def test_production_socket_path_installs_linger_before_connect(self):
        events = []
        class Sock:
            def setsockopt(self, level, option, value): events.append(("linger", level, option, value))
            def getsockopt(self, *args):
                self.assert_linger()
                return struct.pack("ii", 1, 0)
            def assert_linger(self):
                if not events or events[0] != ("linger", socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)):
                    raise AssertionError("linger was not installed before verification")
            def settimeout(self, value): events.append(("timeout", value))
            def connect(self, target):
                self.assert_linger()
                events.append(("connect", target))
            def close(self): events.append(("close",))
        transport = HAHTTPTransport(token_file="unused")
        target = ("127.0.0.1", 8123)
        with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", target)]), patch(
                "socket.socket", return_value=Sock()):
            transport._open_abortive_socket(target, 3)
        self.assertEqual([e[0] for e in events], ["linger", "timeout", "connect"])

    def test_abort_shutdown_rd_then_request_thread_closes_outside_wait_lock(self):
        client_sock, peer = socket.socketpair()
        self.addCleanup(peer.close)
        client_sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        exchange = _Exchange()
        entered, close_allowed = threading.Event(), threading.Event()
        events = []
        class Sock:
            @property
            def _io_refs(self): return client_sock._io_refs
            def fileno(self): return client_sock.fileno()
            def shutdown(self, direction):
                events.append(("shutdown", threading.get_ident(), direction))
                client_sock.shutdown(direction)
            def close(self):
                events.append(("close", threading.get_ident()))
                client_sock.close()
        exchange.sock = Sock()
        exchange.socket_descriptor = client_sock.fileno()
        exchange.linger_verified = True
        def request():
            exchange.worker_ident = threading.get_ident()
            entered.set()
            # recv starts only AFTER abort has shut down the read side. This
            # deterministically reproduces the formerly racy macOS schedule.
            if not close_allowed.wait(3):
                return
            try:
                self.assertEqual(client_sock.recv(1), b"")
            finally:
                exchange.abort()
                exchange.done.set()
        class Done:
            def wait(self, timeout):
                self_timeout = timeout
                if self_timeout > 1:
                    raise AssertionError("unbounded abort wait")
                if not exchange._close_lock.acquire(blocking=False):
                    raise AssertionError("wait held close mutex")
                exchange._close_lock.release()
                close_allowed.set()
                return done.wait(timeout)
            def set(self): done.set()
        done = threading.Event()
        exchange.done = Done()
        worker = threading.Thread(target=request)
        worker.start()
        self.assertTrue(entered.wait(3))
        exchange.abort()
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertTrue(exchange.closed_verified)
        self.assertFalse(exchange.abort_fallback)
        self.assertEqual(events[0], ("shutdown", threading.get_ident(), socket.SHUT_RD))
        self.assertEqual([e[1] for e in events if e[0] == "close"], [worker.ident])

    def test_real_loopback_abort_peer_sees_rst_and_worker_finishes(self):
        self._loopback_abort()

    def test_real_tls_loopback_abort_peer_sees_rst_and_closes_response_wrappers(self):
        self._loopback_abort(tls=True)

    def test_real_tls_socketpair_abort_closes_socket_and_response_wrappers(self):
        self._loopback_abort(tls=True, loopback=False)

    def test_real_tls_socketpair_complete_response_keeps_normal_result(self):
        self._loopback_abort(tls=True, loopback=False, abort=False)

    def test_real_loopback_complete_response_peer_sees_graceful_eof(self):
        self._loopback_abort(abort=False)

    def test_real_tls_loopback_complete_response_peer_sees_graceful_eof(self):
        self._loopback_abort(tls=True, abort=False)

    def test_abort_flag_overrides_graceful_close_after_shutdown_eof(self):
        local, peer = socket.socketpair()
        self.addCleanup(local.close)
        self.addCleanup(peer.close)
        local.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        exchange = _Exchange()
        exchange.sock, exchange.socket_descriptor = local, local.fileno()
        exchange.linger_verified = True
        linger_options = []
        socket_option = socket.socket.setsockopt
        def option(sock, level, name, value):
            if level == socket.SOL_SOCKET and name == socket.SO_LINGER:
                linger_options.append(struct.unpack("ii", value))
            return socket_option(sock, level, name, value)
        class Done:
            def wait(inner, timeout):
                self.assertTrue(exchange.cancelled.is_set())
                self.assertEqual(local.recv(1), b"")
                # Model a reader treating shutdown EOF as a complete reply.
                exchange._close(graceful=True)
                return True
        exchange.done = Done()
        with patch("socket.socket.setsockopt", option):
            exchange.abort()
        self.assertEqual(linger_options, [])
        self.assertTrue(exchange.closed_verified)
        self.assertFalse(exchange.abort_fallback)

    def test_real_tls_abort_wakes_backpressured_writer_without_fallback(self):
        self._backpressured_tls_abort(loopback=False)

    def test_real_tls_loopback_backpressured_abort_peer_sees_rst(self):
        self._backpressured_tls_abort(loopback=True)

    def _backpressured_tls_abort(self, *, loopback):
        server_context, client_context = self._tls_contexts()
        client_context.sslsocket_class = _AbortableSSLSocket
        if loopback:
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.addCleanup(listener.close)
            try:
                listener.bind(("127.0.0.1", 0))
            except PermissionError as exc:
                if os.environ.get("CI") or exc.errno not in (errno.EPERM, errno.EACCES):
                    raise
                self.skipTest("sandbox denies TCP loopback bind; deterministic socketpair abort test runs")
            listener.listen(1)
            listener.settimeout(3)
            local = socket.create_connection(listener.getsockname(), timeout=3)
            remote = listener.accept()[0]
        else:
            local, remote = socket.socketpair()
        self.addCleanup(local.close)
        self.addCleanup(remote.close)
        local.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        local.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        local.settimeout(33)
        release, waiting = threading.Event(), threading.Event()
        errors, cancelled, closures, write_abort_flags = [], [], [], []
        def serve():
            try:
                with server_context.wrap_socket(remote, server_side=True) as sock:
                    sock.settimeout(3)
                    if not release.wait(3): raise AssertionError("writer barrier stalled")
                    # A blocked write may end within a TLS record. Drain raw
                    # queued bytes without the peer generating its own alert.
                    with socket.socket(fileno=sock.detach()) as raw:
                        raw.settimeout(3)
                        while True:
                            try:
                                block = raw.recv(65536)
                            except ConnectionResetError:
                                closures.append("reset")
                                break
                            if not block:
                                closures.append("eof")
                                break
            except BaseException as exc:
                errors.append(type(exc).__name__)
        peer = threading.Thread(target=serve)
        peer.start()
        worker = None
        try:
            wire = client_context.wrap_socket(local, server_hostname="127.0.0.1")
            self.addCleanup(wire.close)
            exchange = _Exchange()
            exchange.sock, exchange.socket_descriptor = wire, wire.fileno()
            exchange.linger_verified = wire.getsockopt(socket.SOL_SOCKET, socket.SO_LINGER, 8) == struct.pack("ii", 1, 0)
            wire._exchange = exchange
            ssl_send = ssl.SSLSocket.send
            def send(sock, *args):
                # Observe entry into OpenSSL without replacing the production
                # cancellation guard. Queued bytes may drain after abort, but
                # no new write may reach OpenSSL after the flag is set.
                if sock is wire:
                    write_abort_flags.append(exchange.cancelled.is_set())
                return ssl_send(sock, *args)
            def write():
                exchange.worker_ident = threading.get_ident()
                try:
                    wire.sendall(b"x" * (512 * 1024))
                except OSError:
                    cancelled.append(True)
                finally:
                    exchange.abort()
                    exchange.done.set()
            select_ready = selectors.DefaultSelector.select
            def wait(selector, timeout):
                if any(key.events & selectors.EVENT_WRITE for key in selector.get_map().values()):
                    waiting.set()
                return select_ready(selector, timeout)
            with patch.object(selectors.DefaultSelector, "select", wait), patch.object(ssl.SSLSocket, "send", send):
                worker = threading.Thread(target=write)
                worker.start()
                self.assertTrue(waiting.wait(3))
                exchange.abort()
                self.assertTrue(exchange.done.is_set())
                self.assertFalse(exchange.abort_fallback)
                self.assertTrue(exchange.closed_verified)
        finally:
            release.set()
            peer.join(4)
            if worker:
                worker.join(4)
                self.assertFalse(worker.is_alive())
        self.assertFalse(peer.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(cancelled, [True])
        self.assertEqual(set(write_abort_flags), {False})
        if loopback:
            self.assertEqual(closures, ["reset"])
        else:
            # AF_UNIX has no TCP reset contract. Linux may report ECONNRESET
            # while macOS reports EOF after the same abortive close.
            self.assertEqual(len(closures), 1)
            self.assertIn(closures[0], ("reset", "eof"))

    def _tls_contexts(self):
        # PUBLIC TEST MATERIAL: this committed self-signed certificate/key pair
        # is exclusively for loopback peers. Production trust is never changed.
        root = Path(__file__).parent / "fixtures" / "ha-test-only"
        server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_context.load_cert_chain(str(root / "server.pem"), str(root / "server-key.pem"))
        return server_context, ssl.create_default_context(cafile=str(root / "server.pem"))

    def _loopback_abort(self, *, tls=False, loopback=True, abort=True):
        if tls:
            server_context, client_context = self._tls_contexts()
        if loopback:
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.addCleanup(listener.close)
            try:
                listener.bind(("127.0.0.1", 0))
            except PermissionError as exc:
                if os.environ.get("CI") or exc.errno not in (errno.EPERM, errno.EACCES):
                    raise
                self.skipTest("sandbox denies TCP loopback bind; deterministic socketpair abort test runs")
            listener.listen(1)
            listener.settimeout(3)
        else:
            local, remote = socket.socketpair()
            self.addCleanup(local.close)
            self.addCleanup(remote.close)
        received, reading, release = threading.Event(), threading.Event(), threading.Event()
        errors, resets = [], []
        def serve():
            try:
                sock = listener.accept()[0] if loopback else remote
                if tls:
                    sock = server_context.wrap_socket(sock, server_side=True)
                with sock:
                    sock.settimeout(3)
                    data = bytearray()
                    while b"\r\n\r\n" not in data:
                        block = sock.recv(4096)
                        if not block: raise AssertionError("request header truncated")
                        data.extend(block)
                    headers, body = data.split(b"\r\n\r\n", 1)
                    length = next(int(line.split(b":", 1)[1]) for line in headers.split(b"\r\n")
                                  if line.lower().startswith(b"content-length:"))
                    while len(body) < length:
                        block = sock.recv(length-len(body))
                        if not block: raise AssertionError("request body truncated")
                        body.extend(block)
                    received.set()
                    # Exercise a blocked HTTPResponse body reader and its real
                    # socket.makefile reference, including over actual TLS.
                    sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n["
                                 + (b"" if abort else b"]"))
                    if not release.wait(3): raise AssertionError("abort barrier stalled")
                    if tls:
                        # Observe raw closure without SSL suppressing ragged
                        # EOF. TLS handshake and encrypted HTTP already ran.
                        sock = socket.socket(fileno=sock.detach())
                    try:
                        if not loopback:
                            # AF_UNIX has no TCP reset semantics; closure and
                            # zero file references are asserted on the client.
                            # It must still close without emitting a TLS alert.
                            if sock.recv(1) != b"":
                                raise AssertionError("peer saw TLS bytes before closure")
                            return
                        block = sock.recv(1)
                        if not abort and block == b"":
                            return
                    except ConnectionResetError:
                        resets.append(True)
                    else:
                        raise AssertionError("peer did not see reset first")
                    finally:
                        sock.close()
            except BaseException as exc:
                errors.append(type(exc).__name__)
        peer = threading.Thread(target=serve)
        peer.start()
        class Timer:
            def __init__(self, *args): self.daemon = True
            def start(self): pass
            def cancel(self): pass
        exchanges = []
        def caller_wait(exchange, timeout):
            exchanges.append(exchange)
            if not received.wait(3):
                raise AssertionError(f"request did not reach peer: {errors}; outcome={getattr(exchange.failure, 'outcome', None)}")
            if not reading.wait(3): raise AssertionError("response body reader did not start")
            if abort:
                return False
            if not exchange.done.wait(3): raise AssertionError("complete response did not finish")
            return True
        port = listener.getsockname()[1] if loopback else 8123
        transport = HAHTTPTransport(token_file="unused", endpoint=f"{'https' if tls else 'http'}://127.0.0.1:{port}",
            socket_factory=None if loopback else lambda *args, **kwargs: local)
        response_read = http.client.HTTPResponse.read
        linger_options = []
        socket_option = socket.socket.setsockopt
        def option(sock, level, name, value):
            if level == socket.SOL_SOCKET and name == socket.SO_LINGER:
                linger_options.append(struct.unpack("ii", value))
            return socket_option(sock, level, name, value)
        connection_connect = http.client.HTTPConnection.connect
        def connect(connection):
            if loopback:
                return connection_connect(connection)
            # AF_UNIX rejects TCP_NODELAY on macOS. Substitute only TCP setup;
            # HTTPSConnection still performs its real verified TLS handshake.
            connection.sock = connection._create_connection(
                (connection.host, connection.port), connection.timeout, connection.source_address)
        def read(response, *args, **kwargs):
            reading.set()
            return response_read(response, *args, **kwargs)
        try:
            with patch("socket.socket.setsockopt", option), patch.object(transport, "_token", return_value="synthetic-test-authority"), patch(
                    "threading.Timer", Timer), patch.object(_Exchange, "wait_for_caller", caller_wait), patch(
                    "http.client.HTTPResponse.read", read), patch("http.client.ssl._create_default_https_context",
                    return_value=client_context if tls else None), patch("http.client.HTTPConnection.connect", connect), patch(
                    "ssl.SSLSocket.shutdown", side_effect=AssertionError("TLS shutdown during abort")), patch(
                    "ssl.SSLSocket.unwrap", side_effect=AssertionError("TLS unwrap during abort")):
                if abort:
                    with self.assertRaises(HARequestError) as caught:
                        transport.http("POST", "/api/services/light/turn_off", dict(entity_id=["light.reference"]), 3)
                    exchange = caught.exception.exchange
                    exchange.abort()
                else:
                    reply = transport.http("POST", "/api/services/light/turn_off", dict(entity_id=["light.reference"]), 3)
                    self.assertEqual((reply.status, reply.value, reply.closed_verified), (200, [], True))
                    exchange = exchanges[0]
            self.assertTrue(exchange.done.is_set())
            self.assertTrue(exchange.closed_verified)
            self.assertFalse(exchange.abort_fallback)
            self.assertEqual(exchange.sock.fileno(), -1)
            self.assertEqual(exchange.sock._io_refs, 0)
            self.assertTrue(exchange.response.isclosed())
        finally:
            release.set()
            peer.join(4)
        self.assertFalse(peer.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(resets, [True] if loopback and abort else [])
        self.assertEqual(linger_options, [(1, 0)] if abort else [(1, 0), (0, 0)])


if __name__ == "__main__":
    unittest.main()
