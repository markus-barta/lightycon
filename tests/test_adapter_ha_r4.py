"""Reviewed HA profiles and abort regressions; synthetic peers only."""

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import errno
import json
import os
from pathlib import Path
import socket
import struct
import threading
import unittest
from unittest.mock import patch

from service.adapters.base import AdapterConfig, AdapterError, PlaySettings
from service.adapters.ha_profiles import HARecoveryProfile, reviewed_profile
from service.adapters.home_assistant import (
    HABinding, HAHTTPTransport, HARequestError, HTTPReply, HomeAssistantAdapter,
    HomeAssistantClient, _Exchange, _changed_states,
)
from service.adapters.lametric_sky_ha import LaMetricSkyHAAdapter
from fakes.ha_fake import FakeHAServer, MemoryRecoveryStore
from test_adapter_ha_shared import fixture, frame
from test_adapter_ha_recovery import uncertain
from test_adapter_interface import ErrorAssertions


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
    adapter = HomeAssistantAdapter(config, client, clock=clock,
        hue_guard=core if integration == "hue" else None)
    if integration == "hue":
        # A direct read-only guard, independent of HA entity state.
        core._guard = "binary_sensor.reference_guard"
        core._states[core._guard] = dict(state="off", attributes={})
    adapter.refresh("health")
    return adapter, client, core, clock


def anchor(adapter, client, core, clock):
    if client.binding.profile.observation_rule == "continuous-events":
        if not client.subscribe():
            raise AssertionError("filtered subscription failed")
    uncertain(adapter, client, core, clock, done=True)
    clock.advance(client.binding.profile.window)
    adapter.refresh("health")
    if client._recovery_anchor is None:
        raise AssertionError("HA-clock anchor not obtained")
    return client._recovery_anchor[1]


class ProfileTests(ErrorAssertions, unittest.TestCase):
    def test_exact_profiles_are_eligible_uncapped_and_match_review_arithmetic(self):
        review = json.loads(Path("docs/ha-integration-profiles.json").read_text())
        self.assertEqual(set(review["integrations"]), {"hue", "nanoleaf", "wled"})
        for integration, seconds in (("hue", 22620), ("nanoleaf", 7720), ("wled", 7500)):
            profile = reviewed_profile(integration)
            self.assertIsInstance(profile, HARecoveryProfile)
            self.assertTrue(profile.eligible)
            self.assertEqual(profile.window, seconds)
            self.assertEqual(profile.window, review["integrations"][integration]["S_seconds"])
            self.assertTrue(profile.commissioning_review)
            self.assertGreater(profile.fetch_seconds, 0)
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
        self.assertRefused("ha-unbound", lambda: sky.set_power(False))
        self.assertEqual(core.calls, [])

    def test_dedicated_user_required_at_selection_truth_and_dispatch(self):
        for user in (None, "", 42, "invalid user", "replacement_user"):
            adapter, client, core, clock = fixture()
            client.dedicated_user = user
            self.assertRefused("ha-unbound", client.validate_selection)
            self.assertEqual(adapter.truth().connection["blocked"], "ha-unbound")
            self.assertRefused("ha-unbound", lambda: adapter.set_power(False))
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
        self.assertRefused("ha-unbound", lambda: other.set_power(False))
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
        other.refresh("health")
        self.assertTrue(other.observe().ambiguous)
        clock.advance(client.binding.profile.window)
        other.refresh("health")
        self.assertFalse(other.observe().ambiguous)
        self.assertIsNone(other.read_frame()["frame"])
        self.assertEqual(len(core.calls), 1)

    def test_null_or_absent_effect_list_refuses_cached_effect_without_type_error(self):
        for absent in (False, True):
            adapter, client, core, clock = fixture()
            adapter.refresh("effect-list")
            effect = adapter.read_effects().items[0].id
            attrs = client._states[client.binding.entities[0]][0]["attributes"]
            if absent:
                attrs.pop("effect_list")
            else:
                attrs["effect_list"] = None
            self.assertRefused("unsupported", lambda: adapter.play_effect(effect, PlaySettings()))
            self.assertEqual(core.calls, [])
            self.assertFalse(adapter.observe().ambiguous)

    def test_anchor_uses_ha_date_only_after_full_s_and_fetch_margin(self):
        adapter, client, core, clock = profiled(count=2)
        uncertain(adapter, client, core, clock, done=True)
        before = list(core.reads)
        clock.advance(client.binding.profile.window - .001)
        adapter.refresh("health")
        self.assertEqual(core.reads, before)
        self.assertIsNone(client._recovery_anchor)
        clock.advance(.001)
        adapter.refresh("health")
        a = client._recovery_anchor[1]
        self.assertEqual(a, int(clock().wall + core.ha_offset))
        self.assertTrue(adapter.observe().ambiguous)
        clock.advance(client.binding.profile.fetch_seconds + .999)
        before = list(core.reads)
        adapter.refresh("health")
        self.assertEqual(core.reads, before)
        clock.advance(1.001)  # integer HA report reaches A+1+F
        adapter.refresh("health")
        self.assertFalse(adapter.observe().ambiguous)
        self.assertEqual(client.clearance_mode, "cleared by relaxation")
        self.assertIsNone(adapter.read_frame()["frame"])
        self.assertEqual(len(core.calls), 1)

    def test_missing_date_never_creates_anchor(self):
        adapter, client, core, clock = profiled()
        core.omit_date = True
        uncertain(adapter, client, core, clock, done=True)
        clock.advance(client.binding.profile.window + 100)
        adapter.refresh("health")
        self.assertIsNone(client._recovery_anchor)
        self.assertTrue(adapter.observe().ambiguous)

    def test_old_missing_report_or_updated_only_never_qualifies_poll(self):
        for report in ("2000-01-01T00:00:00+00:00", "", "bad", "2026-01-01T00:00:00"):
            adapter, client, core, clock = profiled()
            anchor(adapter, client, core, clock)
            core.reported = report
            clock.advance(client.binding.profile.fetch_seconds + 2)
            adapter.refresh("health")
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
        adapter.refresh("health")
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
        adapter.refresh("health")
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
            adapter.refresh("health")
            self.assertTrue(adapter.observe().ambiguous)

    def test_every_entity_must_pass_timestamp_and_full_evidence(self):
        for attrs in ({"assumed_state": True}, {"restored": False}, {"restored": True},
                      {"brightness": None}, {"effect": 42}, {"color_mode": None}, {"hs_color": None}):
            with self.subTest(attrs=attrs):
                adapter, client, core, clock = profiled(count=2)
                anchor(adapter, client, core, clock)
                core.state(1, **attrs)
                clock.advance(client.binding.profile.fetch_seconds + 2)
                adapter.refresh("health")
                self.assertTrue(adapter.observe().ambiguous)
                self.assertEqual(len(core.calls), 1)

    def test_assumed_state_rejected_even_by_attested_observer(self):
        adapter, client, core, clock = fixture()
        uncertain(adapter, client, core, clock, done=True)
        core.qualifying_reports = True
        core.state(0, assumed_state=True)
        clock.advance(client.binding.profile.window)
        adapter.refresh("health")
        self.assertTrue(adapter.observe().ambiguous)

    def test_push_continuity_allows_quiet_state_without_claiming_fresh_report(self):
        for integration in ("hue", "wled"):
            adapter, client, core, clock = profiled(integration)
            core.reported = "2000-01-01T00:00:00+00:00"
            anchor(adapter, client, core, clock)
            clock.advance(client.binding.profile.fetch_seconds + 2)
            adapter.refresh("health")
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
            adapter.refresh("health")
            self.assertIsNone(client._recovery_anchor)
            self.assertTrue(adapter.observe().ambiguous)
            clock.advance(client.binding.profile.window - 1)
            adapter.refresh("health")
            self.assertIsNone(client._recovery_anchor)
            clock.advance(1)
            adapter.refresh("health")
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
            adapter.refresh("health")
            self.assertTrue(adapter.observe().ambiguous)

    def test_recovery_with_real_shared_budget_and_four_bound_entities(self):
        for integration in ("hue", "nanoleaf", "wled"):
            adapter, client, core, clock = profiled(integration, count=4, real_budget=True)
            anchor(adapter, client, core, clock)
            clock.advance(client.binding.profile.fetch_seconds + 2)
            adapter.refresh("health")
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
            other.refresh("health")
            self.assertTrue(other.observe().ambiguous)
            self.assertTrue(all(t == clock().mono for t in restarted._closed_dispatches.values()))
            clock.advance(client.binding.profile.window)
            other.refresh("health")
            self.assertTrue(other.observe().ambiguous)
            clock.advance(client.binding.profile.fetch_seconds + 2)
            other.refresh("health")
            self.assertFalse(other.observe().ambiguous)
            self.assertIsNone(other.read_frame()["frame"])
            self.assertEqual(len(core.calls), 1)

    def test_profile_detector_requarantines_disables_and_persists(self):
        adapter, client, core, clock = profiled()
        anchor(adapter, client, core, clock)
        core.availability(0, "off")
        clock.advance(client.binding.profile.fetch_seconds + 2)
        adapter.refresh("health")
        self.assertFalse(adapter.observe().ambiguous)
        core.availability(0, "on")
        clock.advance(5)
        adapter.refresh("health")
        self.assertTrue(adapter.observe().ambiguous)
        self.assertTrue(client.recovery.value["disabled"])
        restarted = HomeAssistantClient(client.binding, core, clock=clock, budget=client._budget,
            recovery_store=client.recovery._store, dedicated_user="reference_user")
        other = HomeAssistantAdapter(adapter.config, restarted, clock=clock)
        clock.advance(client.binding.profile.window + 1000)
        other.refresh("health")
        self.assertTrue(other.observe().ambiguous)
        self.assertTrue(restarted.recovery.value["disabled"])
        self.assertEqual(len(core.calls), 1)

    def test_context_never_grants_provenance(self):
        adapter, client, core, clock = profiled()
        anchor(adapter, client, core, clock)
        core.reported = "2000-01-01T00:00:00+00:00"
        core._states[client.binding.entities[0]]["context"] = dict(id="own", user_id="reference_user")
        clock.advance(client.binding.profile.fetch_seconds + 2)
        adapter.refresh("health")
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
        adapter.apply_colours(frame(adapter))
        self.assertEqual(adapter.last_dispatch.outcome, "accepted")
        self.assertFalse(adapter.observe().ambiguous)
        for entity, size in (("light." + "x"*250, 1), ("light.reference", 1048576)):
            self.assertRefused("ambiguous-command", lambda: _changed_states(
                [dict(entity_id=entity, state="on", attributes=dict(reference="x"*size))], ()))

    def test_stop_cancels_frame_before_guard_or_permit(self):
        for guard in (False, True):
            adapter, client, core, clock = fixture(hue=guard)
            adapter.apply_colours(frame(adapter))
            checked = []
            def refuse(*args, **kwargs):
                checked.append(True)
                self.assertIsNone(adapter.read_frame()["frame"])
                raise AdapterError("sync-unknown" if guard else "deadline-exceeded")
            if guard:
                adapter._hue_guard.read_guard = refuse
            else:
                adapter._command = type("Permit", (), {"acquire": refuse})()
            self.assertRefused("sync-unknown" if guard else "deadline-exceeded", lambda: adapter.set_power(False))
            self.assertEqual(checked, [True])
            self.assertEqual(len(core.calls), 1)

    def test_earlier_off_in_history_cannot_mask_off_during_on_run(self):
        adapter, client, core, clock = fixture()
        adapter.set_power(False)
        adapter.apply_colours(frame(adapter))
        state = deepcopy(core._states[client.binding.entities[0]])
        state["state"] = "off"
        state["context"] = dict(id="associated", user_id="reference_user")
        adapter._consume_states({client.binding.entities[0]: (state, clock())}, event=True)
        self.assertIsNone(adapter.read_frame()["frame"])
        self.assertEqual(len(core.calls), 2)


class AbortTests(ErrorAssertions, unittest.TestCase):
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
        received, release = threading.Event(), threading.Event()
        errors, resets = [], []
        def serve():
            try:
                sock, _ = listener.accept()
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
                    if not release.wait(3): raise AssertionError("abort barrier stalled")
                    try:
                        sock.recv(1)
                    except ConnectionResetError:
                        resets.append(True)
                    else:
                        raise AssertionError("peer saw clean EOF instead of reset")
            except BaseException as exc:
                errors.append(type(exc).__name__)
        peer = threading.Thread(target=serve)
        peer.start()
        class Timer:
            def __init__(self, *args): self.daemon = True
            def start(self): pass
            def cancel(self): pass
        def caller_wait(exchange, timeout):
            if not received.wait(3): raise AssertionError("request never reached loopback peer")
            return False
        transport = HAHTTPTransport(token_file="unused", endpoint=f"http://127.0.0.1:{listener.getsockname()[1]}")
        try:
            with patch.object(transport, "_token", return_value="synthetic-test-authority"), patch(
                    "threading.Timer", Timer), patch.object(_Exchange, "wait_for_caller", caller_wait):
                with self.assertRaises(HARequestError) as caught:
                    transport.http("POST", "/api/services/light/turn_off", dict(entity_id=["light.reference"]), 3)
            exchange = caught.exception.exchange
            exchange.abort()
            self.assertTrue(exchange.done.is_set())
            self.assertTrue(exchange.closed_verified)
            self.assertFalse(exchange.abort_fallback)
        finally:
            release.set()
            peer.join(4)
        self.assertFalse(peer.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(resets, [True])


if __name__ == "__main__":
    unittest.main()
