"""Deterministic recovery gates: no device access or production credentials."""

from copy import deepcopy
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import socket
import struct
import tempfile
import threading
import unittest
from unittest.mock import patch

from service.adapters.base import AdapterConfig, AdapterError, Moment, RouteObservation, connection_truth, revision
from service.adapters.ha_recovery import HADeviceEvidence, HARecoveryFile, HARecoveryJournal
from service.adapters.home_assistant import (
    HABinding, HABudget, HAHTTPTransport, HARequestError, HTTPReply,
    HomeAssistantAdapter, HomeAssistantClient, _Exchange,
)
from fakes.ha_fake import FakeHA, FakeHAServer, MemoryRecoveryStore
from test_adapter_ha_shared import fixture, frame
from ha_test_support import HAErrorAssertions as ErrorAssertions, call as ha_call, returned, components, bounded_abort_tests, dispatch_batch


def uncertain(adapter, client, core, clock, *, done=False, reply=None):
    exchange = _Exchange()
    exchange.transmitted = True
    exchange.closed_verified = done
    exchange.completed_mono = clock().mono if done else None
    exchange.reply = reply
    if done:
        exchange.done.set()
    def fail(*args):
        error = HARequestError("ambiguous-command", "uncertain")
        error.exchange = exchange
        raise error
    core.after = fail
    result = ha_call(adapter, 'apply_colours', frame(adapter))
    if result.error != "ambiguous-command" or result.outcome != "uncertain":
        raise AssertionError("uncertain fixture unexpectedly accepted")
    core.after = None
    return exchange


class RecoveryTests(ErrorAssertions, unittest.TestCase):
    def test_existing_formula_pending_ledger_survives_nonphysical_config_flags(self):
        adapter, client, core, clock = fixture()
        uncertain(adapter, client, core, clock)
        saved = deepcopy(core.recovery_store.value)
        self.assertEqual(saved["binding"], revision([client.binding.entities, asdict(client.binding.profile), "reference_user"]))
        restarted = HomeAssistantClient(client.binding, core, clock=clock, budget=client._budget,
            recovery_store=core.recovery_store, observe_recovery=core.observe_recovery, dedicated_user="reference_user")
        restored = HomeAssistantAdapter(replace(adapter.config, house_enabled=True, listed_only=True, fallback=True),
            restarted, clock=clock)
        self.assertFalse(restarted.recovery.failed)
        self.assertEqual(restarted.recovery.value, saved)
        self.assertIsNotNone(restored.snapshot().quarantine)
        self.assertTrue(saved["pending"])
        self.assertEqual(core.recovery_store.value, saved)

    def test_before_send_marker_and_startup_preserve_unretired_work(self):
        adapter, client, core, clock = fixture()
        seen = []
        def verify_mark(method, path, body):
            if method == "POST":
                seen.append(deepcopy(core.recovery_store.value))
        core.before = verify_mark
        uncertain(adapter, client, core, clock)
        self.assertEqual(len(seen[0]["pending"]), 1)
        self.assertEqual(len(core.recovery_store.value["pending"]), 1)
        epoch = returned(adapter).quarantine_epoch
        # A new process's clock has no relationship to persisted old times.
        clock.advance(10000)
        restarted = HomeAssistantClient(client.binding, core, clock=clock,
            budget=client._budget, recovery_store=core.recovery_store, observe_recovery=core.observe_recovery, dedicated_user="reference_user")
        other = HomeAssistantAdapter(adapter.config, restarted, clock=clock)
        core.qualifying_reports = True
        ha_call(other, 'refresh', "health")
        self.assertTrue(other.observe().ambiguous)
        self.assertEqual(other._quarantine_epoch, epoch)
        self.assertRefused("ambiguous-command", lambda: ha_call(other, 'set_power', False))
        self.assertEqual(len(core.calls), 1)

    def test_marker_failure_never_transmits_and_retirement_failure_preserves_acceptance(self):
        adapter, client, core, clock = fixture()
        def fail(value):
            raise OSError()
        core.recovery_store.save = fail
        self.assertRefused("device-unreachable", lambda: ha_call(adapter, 'apply_colours', frame(adapter)))
        self.assertEqual(returned(adapter).outcome, "not-sent")
        self.assertEqual(core.calls, [])
        adapter, client, core, clock = fixture()
        original = core.recovery_store.save
        def fail_retirement(value):
            if not value["pending"]:
                raise OSError()
            original(value)
        core.recovery_store.save = fail_retirement
        self.assertRefused("deadline-exceeded", lambda: ha_call(adapter, 'apply_colours', frame(adapter)))
        self.assertEqual(returned(adapter).outcome, "accepted")
        self.assertTrue(returned(adapter).cancelled)
        self.assertEqual(len(core.recovery_store.value["pending"]), 1)

    def test_late_accepted_reclassifies_but_only_full_after_window_evidence_clears(self):
        for sky in (False, True):
            adapter, client, core, clock = fixture(sky=sky)
            exchange = uncertain(adapter, client, core, clock)
            epoch = returned(adapter).quarantine_epoch
            clock.advance(60)
            exchange.reply = HTTPReply(200, [])
            exchange.closed_verified = True
            exchange.completed_mono = clock().mono
            exchange.done.set()
            ha_call(adapter, 'refresh', "health")
            self.assertEqual(adapter.snapshot().dispatches[-1].outcome, "accepted")
            self.assertTrue(adapter.snapshot().dispatches[-1].late_reply)
            self.assertTrue(adapter.observe().ambiguous)
            clock.advance(client.binding.profile.window)
            ha_call(adapter, 'refresh', "health")  # cached/optimistic HA reads cannot clear
            self.assertTrue(adapter.observe().ambiguous)
            core.qualifying_reports = True
            ha_call(adapter, 'refresh', "health")
            self.assertFalse(adapter.observe().ambiguous)
            self.assertEqual(client.clearance_mode, "cleared by relaxation")
            self.assertEqual(core.recovery_store.value["cleared"]["epoch"], epoch)
            self.assertIsNone(adapter.read_frame()["frame"])
            self.assertEqual(len(core.calls), 1)
            self.assertEqual(core.recovery_store.value["pending"], {})

    def test_abort_must_be_verified_and_window_is_not_a_proof(self):
        for closed in (False, True):
            adapter, client, core, clock = fixture()
            exchange = uncertain(adapter, client, core, clock)
            exchange.closed_verified = closed
            exchange.completed_mono = clock().mono
            exchange.done.set()
            core.qualifying_reports = True
            clock.advance(client.binding.profile.window - .001)
            ha_call(adapter, 'refresh', "health")
            self.assertTrue(adapter.observe().ambiguous)
            clock.advance(.001)
            ha_call(adapter, 'refresh', "health")
            self.assertEqual(adapter.observe().ambiguous, not closed)

    def test_evidence_flags_identity_full_fields_epoch_and_time_fail_closed(self):
        mutations = [
            lambda x: replace(x, cached=True), lambda x: replace(x, optimistic=True),
            lambda x: replace(x, restored=True), lambda x: replace(x, origin="ha-get"),
            lambda x: replace(x, epoch=x.epoch + 1), lambda x: replace(x, binding="different"),
            lambda x: replace(x, profile_version="different"),
            lambda x: replace(x, started=Moment(0, 0)),
            lambda x: replace(x, finished=Moment(99999, 99999)),
            lambda x: replace(x, states={}),
        ]
        for missing in ("brightness", "effect", "hs_color", "color_mode"):
            def remove(x, key=missing):
                states = deepcopy(x.states)
                next(iter(states.values()))["attributes"].pop(key)
                return replace(x, states=states)
            mutations.append(remove)
        for mutate in mutations:
            with self.subTest(mutation=mutate):
                adapter, client, core, clock = fixture(count=2)
                uncertain(adapter, client, core, clock, done=True)
                core.qualifying_reports = True
                original = core.observe_recovery
                client._observe_recovery = lambda **kwargs: mutate(original(**kwargs))
                clock.advance(client.binding.profile.window)
                ha_call(adapter, 'refresh', "health")
                self.assertTrue(adapter.observe().ambiguous)
                self.assertEqual(len(core.calls), 1)

    def test_newer_epoch_during_device_observation_cannot_clear(self):
        adapter, client, core, clock = fixture()
        uncertain(adapter, client, core, clock, done=True)
        core.qualifying_reports = True
        original = core.observe_recovery
        def newer(**kwargs):
            evidence = original(**kwargs)
            adapter._quarantine()
            return evidence
        client._observe_recovery = newer
        clock.advance(client.binding.profile.window)
        ha_call(adapter, 'refresh', "health")
        self.assertTrue(adapter.observe().ambiguous)
        self.assertIsNone(core.recovery_store.value["cleared"])

    def test_late_component_acceptance_does_not_complete_an_unsent_batch(self):
        adapter, client, core, clock = fixture(count=4)
        exchange = _Exchange()
        exchange.transmitted = True
        def second(*args):
            if len(core.calls) == 2:
                error = HARequestError("ambiguous-command", "uncertain")
                error.exchange = exchange
                raise error
        core.after = second
        commands = [("turn_on", dict(entity_id=[entity], hs_color=[i * 60, 100]))
                    for i, entity in enumerate(client.binding.entities)]
        self.assertRefused("ambiguous-command", lambda: dispatch_batch(adapter, commands))
        self.assertEqual([p.outcome for p in components(adapter)],
                         ["accepted", "uncertain", "not-sent", "not-sent"])
        exchange.reply = HTTPReply(200, [])
        exchange.closed_verified = True
        exchange.completed_mono = clock().mono
        exchange.done.set()
        ha_call(adapter, 'refresh', "health")
        self.assertEqual([r.outcome for r in adapter.snapshot().dispatches], ["accepted", "accepted"])
        self.assertTrue(adapter.snapshot().dispatches[-1].late_reply)
        # The returned batch is immutable and still accounts for the unsent tail.
        self.assertEqual(returned(adapter).components, ("accepted", "uncertain", "not-sent", "not-sent"))
        self.assertTrue(adapter.observe().ambiguous)
        self.assertEqual(len(core.calls), 2)

    def test_suspected_late_write_recovers_automatically_and_survives_restart(self):
        adapter, client, core, clock = fixture()
        uncertain(adapter, client, core, clock, done=True)
        core.availability(0, "off")  # baseline differs from the uncertain on
        core.qualifying_reports = True
        clock.advance(client.binding.profile.window)
        ha_call(adapter, 'refresh', "health")
        self.assertFalse(adapter.observe().ambiguous)
        core.availability(0, "on")  # command's exact converted colour/brightness
        clock.advance(5)
        ha_call(adapter, 'refresh', "health")
        self.assertTrue(adapter.observe().ambiguous)
        self.assertEqual(core.recovery_store.value["backoff"]["k"], 1)
        self.assertTrue(core.recovery_store.value["quarantined"])
        self.assertEqual(len(core.calls), 1)
        other_client = HomeAssistantClient(client.binding, core, clock=clock, budget=client._budget,
            recovery_store=core.recovery_store, observe_recovery=core.observe_recovery, dedicated_user="reference_user")
        other = HomeAssistantAdapter(adapter.config, other_client, clock=clock)
        clock.advance(1000)
        ha_call(other, 'refresh', "health")
        self.assertFalse(other.observe().ambiguous)
        self.assertEqual(other_client.recovery.value["backoff"]["k"], 1)
        self.assertIsNone(other.read_frame()["frame"])

    def test_missing_profile_or_observer_is_unbound_and_fallback_has_no_effect(self):
        adapter, client, core, clock = fixture()
        self.assertEqual(adapter.truth().state, "ready")
        for profile in (None, replace(core.profile, reviewed=False),
                        replace(core.profile, admission_seconds=float("inf"))):
            binding = replace(client.binding, profile=profile)
            unbound = HomeAssistantClient(binding, core, clock=clock, budget=client._budget,
                recovery_store=MemoryRecoveryStore(), observe_recovery=core.observe_recovery, dedicated_user="reference_user")
            selected = HomeAssistantAdapter(adapter.config, unbound, clock=clock)
            self.assertEqual(selected.truth().connection["blocked"], "ha-unbound")
            self.assertRefused("ha-unbound", lambda: ha_call(selected, 'pairing_start'))
            self.assertRefused("ha-unbound", lambda: ha_call(selected, 'set_power', False))
            self.assertRefused("ha-unbound", unbound.validate_selection)
            direct = replace(adapter.config, mode="direct", fallback=True)
            observations = RouteObservation(selected="direct", direct_health=clock().mono)
            before = connection_truth(direct, observations, clock())
            self.assertRefused("ha-unbound", lambda: HomeAssistantAdapter(
                direct, unbound, clock=clock, selected_fallback=True))
            self.assertEqual(connection_truth(direct, observations, clock()), before)
            self.assertEqual(before.state, "ready")
            self.assertEqual(adapter.truth().state, "ready")
            self.assertIsNone(adapter.truth().connection["blocked"])
        no_observer = HomeAssistantClient(client.binding, core, clock=clock, budget=client._budget,
            recovery_store=MemoryRecoveryStore())
        selected = HomeAssistantAdapter(adapter.config, no_observer, clock=clock)
        self.assertEqual(selected.truth().connection["blocked"], "ha-unbound")
        self.assertEqual(core.calls, [])

    def test_file_journal_fsync_replace_reopen_and_corruption_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "recovery.json"
            file = HARecoveryFile(path, create=True)
            journal = HARecoveryJournal(file, "reference_binding")
            journal.mark("reference_dispatch", "turn_on", dict(entity_id=["light.reference_0"]))
            epoch = journal.quarantine()
            self.assertEqual(HARecoveryJournal(HARecoveryFile(path), "reference_binding").value["epoch"], epoch)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with patch("os.fsync", side_effect=OSError()):
                self.assertRefused("device-unreachable", lambda: journal.retire("reference_dispatch"))
            self.assertTrue(journal.failed)
            self.assertTrue(HARecoveryJournal(HARecoveryFile(path), "other_binding").failed)
            path.write_text("{")
            self.assertTrue(HARecoveryJournal(HARecoveryFile(path), "reference_binding").failed)


@bounded_abort_tests
class DrainTransportTests(ErrorAssertions, unittest.TestCase):
    def test_real_socket_linger_late_reply_and_no_reuse(self):
        self._wire_drain(abort=False)

    def test_real_socket_abort_closes_wrappers_and_descriptor(self):
        self._wire_drain(abort=True)

    def _wire_drain(self, *, abort):
        server = FakeHAServer(socketpairs=True)
        server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)
        received, release = threading.Event(), threading.Event()
        def hold(*args):
            received.set()
            if not release.wait(5):
                raise AssertionError("fixture barrier was not released")
        server.core.after = hold
        exchanges, timers = [], []
        def caller_wait(exchange, timeout):
            exchanges.append(exchange)
            self.assertTrue(received.wait(3))
            self.assertTrue(exchange.transmitted)
            self.assertEqual(exchange.sock.getsockopt(socket.SOL_SOCKET, socket.SO_LINGER, 8),
                             struct.pack("ii", 1, 0))
            return False  # deterministic caller-deadline boundary after transmission
        class Timer:
            def __init__(self, seconds, callback):
                self.seconds, self.callback, self.daemon = seconds, callback, False
                timers.append(self)
            def start(self): pass
            def cancel(self): pass
        transport = server.transport()
        try:
            with patch("socket.create_connection", side_effect=server.connect), patch(
                    "threading.Timer", Timer), patch.object(_Exchange, "wait_for_caller", caller_wait):
                with self.assertRaises(HARequestError) as caught:
                    transport.http("POST", "/api/services/light/turn_on",
                                   dict(entity_id=["light.reference_0"]), 3)
                exchange = caught.exception.exchange
                self.assertEqual(caught.exception.outcome, "uncertain")
                self.assertEqual(timers[0].seconds, 63)
                self.assertFalse(exchange.done.is_set())
                descriptor = exchange.sock.fileno()
                if abort:
                    timers[0].callback()
                release.set()
                self.assertTrue(exchange.done.wait(3))
                self.assertTrue(exchange.closed_verified)
                self.assertEqual(exchange.sock.fileno(), -1)
                with self.assertRaises(OSError):
                    os.fstat(descriptor)
                if not abort:
                    self.assertEqual(exchange.reply.status, 200)
                    self.assertIsInstance(exchange.reply.value, list)
                self.assertEqual(len(server.core.calls), 1)
                self.assertFalse(server.core.violations)
        finally:
            release.set()

    def test_drain_holds_shared_permit_and_counts_until_completion(self):
        adapter, client, core, clock = fixture(real_budget=True)
        exchange = uncertain(adapter, client, core, clock)
        self.assertIs(client._budget._drain, exchange)
        before = list(core.reads)
        ha_call(adapter, 'refresh', "health")
        self.assertEqual(core.reads, before)
        self.assertRefused("deadline-exceeded", lambda: client.request("GET", "/api/"))
        exchange.closed_verified = True
        exchange.completed_mono = clock().mono
        exchange.done.set()
        client.request("GET", "/api/")
        self.assertIsNone(client._budget._drain)


if __name__ == "__main__":
    unittest.main()
