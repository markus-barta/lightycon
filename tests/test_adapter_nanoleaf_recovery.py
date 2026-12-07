"""Round-four recovery, scheduler and playback regressions; synthetic only."""

from dataclasses import asdict, replace
from copy import deepcopy
import errno
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from service.adapters.base import AdapterError, PlaySettings, Sample, revision
from service.adapters.memory import ManualClock
from service.adapters.nanoleaf import (
    AbortEvidence, ControllerLane, HTTPReply, MIN_RESPONSE_ALLOWANCE, NanoleafAdapter, RecoveryJournal,
    SocketHTTPTransport, TransportFailure,
)
from fakes.nanoleaf_fake import CompletedRequest
from test_adapter_nanoleaf import ErrorAssertions, _call
from test_adapter_nanoleaf import adapter_fixture, frame, warm


class RoundFourRegressions(ErrorAssertions, unittest.TestCase):
    def test_skipped_health_stays_due_until_next_tick_then_off_succeeds(self):
        adapter, fake, clock = adapter_fixture()
        adapter.tick()
        clock.advance(6)
        previous = adapter._attempted['health']
        adapter._lane._lock.acquire()
        try:
            adapter.tick()
        finally:
            adapter._lane._lock.release()
        self.assertEqual(adapter._attempted['health'], previous)
        clock.advance(1)
        adapter.tick()
        self.assertEqual(adapter.truth().state, 'ready')
        _call(adapter, 'set_power', False)
        self.assertEqual(fake.commands[-1].operation, 'off')

    def test_default_is_uniform_including_control_square_without_orientation(self):
        adapter, fake, _ = adapter_fixture(irregular=True)
        warm(adapter)
        self.assertEqual(adapter.read_layout().reason, 'orientation-unconfirmed')
        _call(adapter, 'set_power', True, colour={'hue': 120, 'sat': 100})
        bulk = next(c for c in fake.commands if c.points)
        self.assertEqual(bulk.points, ('panel:11', 'panel:12', 'panel:19'))
        self.assertEqual(bulk.fields, ((11, 0, 255, 0), (12, 0, 255, 0), (19, 0, 255, 0)))
        self.assertIsNone(adapter.read_frame()['frame'])

    def test_observed_off_cancels_and_cannot_be_overwritten_by_next_frame(self):
        adapter, fake, _ = adapter_fixture()
        warm(adapter)
        good = frame(adapter)
        _call(adapter, 'apply_colours', good)
        fake.state['on']['value'] = False
        _call(adapter, 'refresh', 'health')
        writes = list(fake.commands)
        self.assertIsNone(adapter.read_frame()['frame'])
        self.assertRefused('deadline-exceeded', lambda: _call(adapter, 'apply_colours', good))
        self.assertEqual(fake.commands, writes)

    def test_cancel_hook_runs_without_snapshot_lock_on_every_safety_path(self):
        acquired = []
        adapter, fake, _ = adapter_fixture()
        def cancel(*_):
            def read():
                ok = adapter._lock.acquire(timeout=.2)
                acquired.append(ok)
                if ok:
                    adapter._lock.release()
            thread = threading.Thread(target=read)
            thread.start()
            thread.join(1)
            self.assertFalse(thread.is_alive())
        adapter._cancel_pending = cancel
        warm(adapter)
        _call(adapter, 'apply_colours', frame(adapter))
        fake.fault = 'timeout-after-write'
        self.assertRefused('ambiguous-command', lambda: _call(adapter, 'set_power', False))
        fake.fault = 'unauthorized'
        _call(adapter, 'refresh', 'layout')
        self.assertTrue(acquired)
        self.assertTrue(all(acquired), acquired)

    def test_local_second_component_collision_does_not_cancel_playback(self):
        adapter, fake, _ = adapter_fixture()
        warm(adapter)
        generation = adapter._generation
        fake.after = lambda *_: adapter._lane._observation_waiting.set()
        self.assertRefused('deadline-exceeded', lambda: _call(adapter, 'apply_colours', frame(adapter)))
        self.assertEqual(adapter.dispatch_status().outcome, 'known-partial')
        self.assertFalse(adapter.dispatch_status().cancelled)
        self.assertEqual(adapter._generation, generation)
        self.assertFalse(adapter.observe().ambiguous)

    def test_reserved_health_capacity_prevents_adversarial_frame_starvation(self):
        adapter, fake, clock = adapter_fixture()
        adapter.tick()
        good = frame(adapter, settings=PlaySettings(brightness=100))
        for _ in range(65):
            result = _call(adapter, 'apply_colours', good)
            if result.error:
                self.assertEqual(result.error, 'deadline-exceeded')
                self.assertFalse(result.cancelled)
            adapter.tick()
            self.assertEqual(adapter.truth().state, 'ready')
            clock.advance(1)
        times = [at for method, name, at in fake.requests if (method, name) == ('GET', '/state')]
        self.assertGreater(len(times), 8)
        self.assertTrue(all(5 <= b - a <= 10 for a, b in zip(times, times[1:])), times)
        self.assertFalse(adapter.observe().ambiguous)

    def test_due_health_reserves_capacity_before_scheduler_attempts_a_poll(self):
        adapter, fake, clock = adapter_fixture()
        adapter.tick()
        good = frame(adapter, settings=PlaySettings(brightness=100))
        clock.advance(6)
        before = list(fake.commands)
        self.assertFalse(adapter._lane._observation_waiting.is_set())
        self.assertRefused('deadline-exceeded', lambda: _call(adapter, 'apply_colours', good))
        self.assertEqual(fake.commands, before)
        adapter.tick()
        _call(adapter, 'apply_colours', good)
        self.assertEqual(adapter.truth().state, 'ready')

    def test_running_frame_does_not_reassert_power_after_a_local_component_failure(self):
        adapter, fake, _ = adapter_fixture()
        warm(adapter)
        good = frame(adapter, settings=PlaySettings(brightness=100))
        _call(adapter, 'apply_colours', good)
        fake.fault = 'timeout-before-write'
        self.assertRefused('device-unreachable', lambda: _call(adapter, 'apply_colours', good))
        self.assertIsNone(adapter._state)
        fake.fault = None
        before = len(fake.requests)
        _call(adapter, 'apply_colours', good)
        self.assertEqual([row[:2] for row in fake.requests[before:]], [('PUT', '/effects')])

    def test_brightness_takeover_cancels_without_restoring_and_explicit_start_can_resume(self):
        adapter, fake, _ = adapter_fixture()
        warm(adapter)
        good = frame(adapter)
        _call(adapter, 'apply_colours', good)
        fake.state['brightness']['value'] = 7
        before = list(fake.commands)
        _call(adapter, 'refresh', 'health')
        self.assertIsNone(adapter.read_frame()['frame'])
        self.assertRefused('deadline-exceeded', lambda: _call(adapter, 'apply_colours', good))
        self.assertEqual(fake.commands, before)
        _call(adapter, 'apply_colours', good, intent_on=True)
        self.assertEqual(fake.state['brightness']['value'], good.settings.brightness)

    def test_refused_new_intent_cannot_rearm_queued_power_on_frames(self):
        adapter, fake, _ = adapter_fixture()
        warm(adapter)
        good = frame(adapter)
        _call(adapter, 'apply_colours', good)
        fake.state['on']['value'] = False
        _call(adapter, 'refresh', 'health')
        self.assertRefused('bad-request', lambda: _call(adapter, 'apply_colours', None, intent_on=True))
        self.assertTrue(adapter._ownership_lost)
        adapter._lane._lock.acquire()
        try:
            self.assertRefused('deadline-exceeded', lambda: _call(adapter, 'set_power', True))
        finally:
            adapter._lane._lock.release()
        self.assertTrue(adapter._ownership_lost)
        self.assertRefused('deadline-exceeded', lambda: _call(adapter, 'apply_colours', good))

    def test_effect_takeover_cancels_without_reasserting_temporary_display(self):
        for surface in ('current', 'effect-list', 'current-without-catalogue'):
            adapter, fake, _ = adapter_fixture()
            if surface == 'current-without-catalogue':
                _call(adapter, 'refresh', 'health')
                _call(adapter, 'refresh', 'layout')
            else:
                warm(adapter)
            good = frame(adapter)
            _call(adapter, 'apply_colours', good)
            fake.current = 'Second'
            before = list(fake.commands)
            _call(adapter, 'refresh', 'current' if surface == 'current-without-catalogue' else surface)
            self.assertIsNone(adapter.read_frame()['frame'])
            self.assertRefused('deadline-exceeded', lambda: _call(adapter, 'apply_colours', good))
            self.assertEqual(fake.commands, before)

    def test_unverified_default_membership_and_expired_layout_refuse_after_local_cancel(self):
        for kind in ('firmware', 'membership', 'expired'):
            adapter, fake, clock = adapter_fixture(verified=kind != 'firmware')
            warm(adapter)
            if kind == 'membership':
                fake.layout['layout']['positionData'].pop()
                fake.layout['layout']['numPanels'] = 1
                _call(adapter, 'refresh', 'layout')
            if kind == 'expired':
                clock.advance(901)
                _call(adapter, 'refresh', 'health')
            generation = adapter._generation
            self.assertRefused('cache-stale' if kind == 'expired' else 'unsupported',
                               lambda: _call(adapter, 'set_power', True, colour={'hue': 0, 'sat': 100}))
            self.assertGreater(adapter._generation, generation)
            self.assertEqual(fake.commands, [])

    def test_state_422_and_complete_controller_error_bodies_are_definite(self):
        for status in (400, 401, 403, 404, 422):
            adapter, fake, _ = adapter_fixture()
            warm(adapter)
            fake.request = lambda *a, **k: HTTPReply(status, b'{"error":"fixture"}', controller_response=True)
            word = 'not-paired' if status in (401, 403) else 'bad-request' if status == 400 else 'unsupported'
            self.assertRefused(word, lambda: _call(adapter, 'set_power', False))
            self.assertEqual(adapter.dispatch_status().outcome, 'definitely-rejected')
            self.assertFalse(adapter.observe().ambiguous)
        adapter, fake, _ = adapter_fixture()
        warm(adapter)
        fake.request = lambda *a, **k: HTTPReply(422, b'{}', controller_response=True)
        self.assertRefused('ambiguous-command', lambda: _call(adapter, 'apply_colours', frame(adapter)))
        self.assertEqual(adapter.dispatch_status().outcome, 'uncertain')

    def test_transport_and_durable_journal_are_both_required_before_writing(self):
        for missing in ('transport', 'journal'):
            adapter, fake, _ = adapter_fixture()
            warm(adapter)
            if missing == 'transport':
                fake.reconciliation_barrier = None
                fake.recovery_capable = False
            else:
                adapter._recovery_store = None
            self.assertFalse(adapter.capabilities().on_off)
            self.assertRefused('unsupported', lambda: _call(adapter, 'set_power', False))
            self.assertEqual(adapter.dispatch_status().outcome, 'not-sent')
            self.assertEqual(fake.commands, [])

    def test_permit_wait_coalesces_obsolete_stop_and_preserves_latest_look(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        adapter._lane._lock.acquire()
        entered, release = threading.Event(), threading.Event()
        errors = []
        def wait(_):
            entered.set()
            if not release.wait(2):
                raise AssertionError('test barrier')
        adapter._lane.wait = wait
        def stop():
            result = _call(adapter, 'set_power', False)
            if result.error:
                errors.append(result)
        worker = threading.Thread(target=stop)
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            # The old Stop has already cancelled locally. A newer intent bumps
            # its generation before its permit becomes available.
            generation = adapter._generation
            adapter.invalidate()
            adapter._lane._lock.release()
            release.set()
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertGreater(adapter._generation, generation)
            self.assertEqual([e.error for e in errors], ['deadline-exceeded'])
            self.assertEqual(errors[0].outcome, 'not-sent')
            self.assertEqual(fake.commands, [])
        finally:
            release.set()
            worker.join(2)
        adapter._lane.wait = clock.advance
        _call(adapter, 'set_power', True)
        self.assertEqual(fake.commands[-1].operation, 'colour')


class PendingReply:
    """An applied request whose response remains owned by the physical lane."""
    def __init__(self, clock, evidence=None):
        self.clock, self.reply = clock, None
        self.aborts = []
        self.evidence = evidence or AbortEvidence(True, True, True, True)

    def wait(self, timeout):
        if self.reply is None:
            self.clock.advance(timeout)
        return self.reply

    def abort(self):
        self.aborts.append(self.clock().mono)
        return self.evidence


class RecoveryTests(ErrorAssertions, unittest.TestCase):
    def pending(self, *, bulk=False, evidence=None, on=False):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        fake.reconciliation_barrier = None  # exercise A7, never the fake proof
        pending = PendingReply(clock, evidence)
        begin = fake.begin_request
        def request(method, resource, **kwargs):
            self.assertTrue(fake.recovery_store.value['work'])  # before transmission
            self.assertTrue(kwargs['is_current']())
            self.assertEqual(kwargs['timeout'], receipt + 33 - clock().mono)
            begin(method, resource, **kwargs)  # applied once; withhold its reply
            return pending
        fake.begin_request = request
        receipt = clock().mono
        command = frame(adapter, settings=PlaySettings(brightness=100)) if bulk else None
        self.assertRefused('ambiguous-command', lambda: _call(adapter, 'apply_colours', command) if bulk else _call(adapter, 'set_power', on))
        self.assertEqual(clock().mono, receipt + 3)
        self.assertEqual(adapter.dispatch_status().outcome, 'uncertain')
        self.assertTrue(adapter.dispatch_status().cancelled)
        return adapter, fake, clock, pending, receipt, command

    def clear_by_relaxation(self):
        adapter, fake, clock, pending, receipt, _ = self.pending()
        fake.state['on']['value'] = True  # observed result differs from the lost off
        clock.advance(30)
        adapter.tick()
        self.assertEqual(pending.aborts, [receipt + 33])
        clock.advance(5)
        adapter.tick()
        self.assertFalse(adapter.observe().ambiguous)
        self.assertEqual(adapter._reconciled['clearance'], 'cleared by relaxation')
        self.assertEqual(fake.recovery_store.value['clearance']['method'], 'cleared by relaxation')
        return adapter, fake, clock

    def test_drain_holds_one_request_and_budgets_until_D_then_waits_S(self):
        adapter, fake, clock, pending, receipt, _ = self.pending()
        requests, writes = list(fake.requests), list(fake.commands)
        self.assertTrue(adapter._lane._lock.locked())
        for _ in range(29):
            clock.advance(1)
            adapter.tick()
            self.assertTrue(adapter.observe().ambiguous)
            self.assertEqual(fake.requests, requests)
        self.assertEqual(pending.aborts, [])
        self.assertRefused('ambiguous-command', lambda: _call(adapter, 'set_power', True))
        clock.advance(1)
        adapter.tick()
        self.assertFalse(adapter._lane._lock.locked())
        self.assertEqual(pending.aborts, [receipt + 33])
        self.assertEqual(fake.requests, requests)
        clock.advance(4.999)
        _call(adapter, 'reconcile')
        self.assertTrue(adapter.observe().ambiguous)
        self.assertEqual(fake.requests, requests)
        clock.advance(.001)
        _call(adapter, 'reconcile')
        self.assertFalse(adapter.observe().ambiguous)
        reads = [r for r in fake.requests[len(requests):] if r[0] == 'GET']
        self.assertEqual([r[1] for r in reads], ['/state', '/effects/select'])
        self.assertTrue(all(r[2] >= receipt + 38 for r in reads))
        self.assertEqual(fake.commands, writes)
        self.assertIsNone(adapter.read_frame()['frame'])

    def test_late_accepted_or_rejected_reply_reclassifies_without_clearing_or_publishing(self):
        for status, outcome in ((204, 'accepted'), (422, 'definitely-rejected')):
            adapter, fake, clock, pending, _, _ = self.pending()
            adapter.invalidate()
            clock.advance(2)
            pending.reply = HTTPReply(status, controller_response=True)
            adapter.tick()
            self.assertEqual(adapter.dispatch_status().outcome, outcome)
            self.assertTrue(adapter.dispatch_status().cancelled)
            self.assertTrue(adapter.observe().ambiguous)
            self.assertIsNone(adapter.read_frame()['frame'])
            self.assertFalse(adapter._lane._lock.locked())
            clock.advance(5)
            _call(adapter, 'reconcile')
            self.assertFalse(adapter.observe().ambiguous)
            self.assertEqual(len(fake.commands), 1)

    def test_late_reply_with_reviewed_barrier_still_requires_full_observation(self):
        adapter, fake, _, pending, _, _ = self.pending()
        fake.reconciliation_barrier = lambda *a, **k: True
        pending.reply = HTTPReply(204, controller_response=True)
        fake.state.pop('hue')
        adapter.tick()
        self.assertTrue(adapter.observe().ambiguous)
        fake.state['hue'] = {'value': 0}
        _call(adapter, 'reconcile')
        self.assertFalse(adapter.observe().ambiguous)
        self.assertEqual(adapter._reconciled['clearance'], 'proof-based')
        self.assertIsNone(adapter.read_frame()['frame'])

    def test_reserved_effect_markers_never_qualify_for_clearance(self):
        for value in ('*Dynamic*', '*ExtControl*'):
            adapter, fake, clock, _, _, _ = self.pending()
            clock.advance(30)
            adapter.tick()
            clock.advance(5)
            fake.current = value
            _call(adapter, 'reconcile')
            self.assertTrue(adapter.observe().ambiguous)

    def test_accepted_partial_batch_clears_previous_complete_frame(self):
        adapter, fake, _ = adapter_fixture()
        warm(adapter)
        good = frame(adapter)
        _call(adapter, 'apply_colours', good)
        self.assertIsNotNone(adapter.read_frame()['frame'])
        changed = replace(good, settings=PlaySettings(brightness=23))
        fake.after = lambda *_: setattr(fake, 'reply_status', 400)
        self.assertRefused('bad-request', lambda: _call(adapter, 'apply_colours', changed))
        self.assertEqual(adapter.dispatch_status().outcome, 'known-partial')
        self.assertIsNone(adapter.read_frame()['frame'])

    def test_every_abort_property_is_required_and_no_elapsed_time_substitutes(self):
        for field in ('linger_zero', 'wrappers_closed', 'descriptor_closed', 'never_reused'):
            evidence = replace(AbortEvidence(True, True, True, True), **{field: False})
            adapter, fake, clock, pending, _, _ = self.pending(evidence=evidence)
            clock.advance(3600)
            writes = list(fake.commands)
            adapter.tick()
            clock.advance(3600)
            adapter.tick()
            self.assertTrue(adapter.observe().ambiguous, field)
            self.assertEqual(fake.commands, writes)

    def test_bulk_relaxation_requires_complete_meaningful_panel_evidence(self):
        adapter, fake, clock, _, _, good = self.pending(bulk=True)
        clock.advance(35)
        adapter.tick()
        clock.advance(5)
        _call(adapter, 'reconcile')
        self.assertTrue(adapter.observe().ambiguous)
        adapter._bulk_reconciler = lambda *a, **k: good.samples[:1]
        _call(adapter, 'reconcile')
        self.assertTrue(adapter.observe().ambiguous)
        adapter._bulk_reconciler = lambda *a, **k: good.samples
        _call(adapter, 'reconcile')
        self.assertFalse(adapter.observe().ambiguous)
        self.assertIsNone(adapter.read_frame()['frame'])

    def test_relaxation_never_bypasses_guards_or_a_newer_epoch(self):
        for fields in ({'external_sync': True}, {'guard_known': False}, {'selected': 'home-assistant'}):
            adapter, fake, clock, _, _, _ = self.pending()
            clock.advance(30)
            adapter.tick()
            clock.advance(5)
            adapter._obs = replace(adapter._obs, **fields)
            before = list(fake.requests)
            _call(adapter, 'reconcile')
            self.assertTrue(adapter.observe().ambiguous)
            self.assertEqual(fake.requests, before)
        adapter, fake, clock, _, _, _ = self.pending()
        clock.advance(30)
        adapter.tick()
        clock.advance(5)
        old = adapter._epoch
        fake.after = lambda *_: adapter._quarantine(dict(components=[], kinds={'power'}, cancelled=False))
        _call(adapter, 'reconcile')
        self.assertTrue(adapter.observe().ambiguous)
        self.assertGreater(adapter._epoch.number, old.number)

    def test_old_close_evidence_cannot_cover_a_newer_dispatch_ordinal(self):
        adapter, _, clock, pending, _, _ = self.pending()
        clock.advance(30)
        adapter.tick()
        through = adapter._ordinal
        adapter._ordinal += 1
        adapter._work[adapter._ordinal] = dict(ordinal=adapter._ordinal, kind='effect',
                                               target={'on': True, 'effect': 'Second'})
        adapter._quarantine(dict(components=[], kinds={'effect'}, cancelled=False))
        adapter._closed_for_relaxation(pending, clock().mono, through)
        clock.advance(5)
        _call(adapter, 'reconcile')
        self.assertTrue(adapter.observe().ambiguous)

    def test_suspected_late_write_requarantines_then_recovers_with_persisted_backoff(self):
        adapter, fake, clock = self.clear_by_relaxation()
        self.assertIsNone(adapter.read_frame()['frame'])
        generation = adapter._generation
        fake.state['on']['value'] = False
        clock.advance(5)
        adapter.tick()
        self.assertTrue(adapter.observe().ambiguous)
        self.assertEqual(adapter._suspicions, 1)
        self.assertGreater(adapter._generation, generation)
        self.assertEqual(adapter._reconciled['violation'], 'suspected late-write violation')
        self.assertEqual(fake.recovery_store.value['suspicions'], 1)
        self.assertEqual(fake.recovery_store.value['clearance']['violation'], 'suspected late-write violation')
        restarted = NanoleafAdapter(adapter.config, transport=fake, clock=clock, wait=clock.advance,
                                    load_credential=fake.load, reviewed_panels=(11, 12),
                                    recovery_store=fake.recovery_store)
        clock.advance(10)
        restarted.tick()
        self.assertFalse(restarted.observe().ambiguous)
        self.assertEqual(restarted._suspicions, 1)
        self.assertEqual(len(fake.commands), 1)

    def test_current_intent_match_is_not_a_late_write_and_monitor_is_bounded(self):
        adapter, fake, clock = self.clear_by_relaxation()
        # A newly accepted off is now the current intent, even though it also
        # matches the old lost off; coincidence establishes no provenance.
        fake.begin_request = lambda m, r, **k: CompletedRequest(
            lambda: fake.request(m, r, **k))
        _call(adapter, 'set_power', False)
        clock.advance(5)
        adapter.tick()
        self.assertFalse(adapter.observe().ambiguous)
        clock.advance(601)
        adapter.tick()
        self.assertIsNone(adapter._monitor)
        self.assertEqual(adapter._suspicions, 0)

    def test_diagnostic_observations_respect_poll_floor_and_health_failure_is_immediate(self):
        adapter, fake, clock = self.clear_by_relaxation()
        before = list(fake.requests)
        clock.advance(1)
        adapter.tick()
        self.assertEqual(fake.requests, before)
        clock.advance(4)
        fake.fault = 'offline'
        generation = adapter._generation
        adapter.tick()
        self.assertEqual(adapter.truth().state, 'offline')
        self.assertGreater(adapter._generation, generation)
        self.assertIsNone(adapter.observe().direct_health)

    def test_diagnostic_off_cancels_before_waiting_for_current_effect_evidence(self):
        adapter, fake, clock = self.clear_by_relaxation()
        fake.begin_request = lambda m, r, **k: CompletedRequest(lambda: fake.request(m, r, **k))
        _call(adapter, 'apply_colours', frame(adapter))
        fake.state['on']['value'] = False
        clock.advance(5)
        original = fake.request
        checked = []
        def read(method, resource, **kwargs):
            if resource == '/effects/select':
                self.assertIsNone(adapter.read_frame()['frame'])
                checked.append(True)
            return original(method, resource, **kwargs)
        fake.request = read
        adapter.tick()
        self.assertTrue(checked)
        self.assertTrue(adapter.observe().ambiguous)

    def test_native_then_static_intents_do_not_retain_obsolete_effect_or_pixel_targets(self):
        adapter, fake, clock, _, _, _ = self.pending(on=True)
        fake.state['on']['value'] = False
        clock.advance(30)
        adapter.tick()
        clock.advance(5)
        adapter.tick()
        self.assertFalse(adapter.observe().ambiguous)
        fake.begin_request = lambda m, r, **k: CompletedRequest(lambda: fake.request(m, r, **k))
        effect = adapter.read_effects().items[0].id
        settings = PlaySettings(brightness=79)
        _call(adapter, 'play_effect', effect, settings)
        _call(adapter, 'apply_colours', frame(adapter, settings=settings))
        self.assertEqual(adapter._intent['effect'], '*Static*')
        clock.advance(5)
        adapter.tick()
        self.assertFalse(adapter.observe().ambiguous)
        _call(adapter, 'play_effect', effect, settings)
        self.assertNotIn('pixels', adapter._intent)

    def test_crash_before_response_classification_preserves_potential_work(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        fake.reconciliation_barrier = None
        captured = []
        def crash_boundary(*_):
            self.assertIsNone(adapter._epoch)
            saved = deepcopy(fake.recovery_store.value)
            self.assertEqual(saved['work'][0]['target'], {'on': False})
            self.assertNotIn('mono', json.dumps(saved))
            new_clock = ManualClock(mono=0)
            restarted = NanoleafAdapter(adapter.config, transport=fake, clock=new_clock,
                                        wait=new_clock.advance, load_credential=fake.load,
                                        reviewed_panels=(11, 12), recovery_store=fake.recovery_store)
            self.assertTrue(restarted.observe().ambiguous)
            captured.append(restarted)
        fake.before = crash_boundary
        _call(adapter, 'set_power', False)
        restarted = captured[0]
        restarted.clock.advance(3600)
        restarted.tick()
        self.assertTrue(restarted.observe().ambiguous)
        self.assertIsNone(restarted._relax_after)

    def test_untrusted_or_failed_journal_never_allows_transmission(self):
        adapter, fake, _ = adapter_fixture()
        fake.recovery_store.value = {'version': 1, 'binding': 'wrong'}
        restarted = NanoleafAdapter(adapter.config, transport=fake, clock=adapter.clock,
                                    wait=adapter.clock.advance, load_credential=fake.load,
                                    reviewed_panels=(11, 12), recovery_store=fake.recovery_store)
        self.assertTrue(restarted.observe().ambiguous)
        adapter, fake, _ = adapter_fixture()
        warm(adapter)
        fake.recovery_store.save = lambda _: False
        self.assertRefused('ambiguous-command', lambda: _call(adapter, 'set_power', False))
        self.assertEqual(fake.commands, [])
        self.assertEqual(adapter.dispatch_status().outcome, 'not-sent')

    def test_atomic_file_journal_roundtrip_contains_no_credential_or_clock(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = RecoveryJournal(Path(directory) / 'recovery.json')
            self.assertIsNone(journal.load())
            adapter, fake, _ = adapter_fixture(recovery_store=journal)
            warm(adapter)
            _call(adapter, 'set_power', False)
            saved = journal.load()
            self.assertEqual(saved['work'][0]['target'], {'on': False})
            self.assertEqual(adapter._work, {})  # retirement is in memory only
            self.assertNotIn(fake.load().decode(), json.dumps(saved))
            self.assertEqual((Path(directory) / 'recovery.json').stat().st_mode & 0o777, 0o600)

    def test_acknowledged_bulk_uses_one_durable_transaction_and_retains_crash_marker(self):
        adapter, fake, _ = adapter_fixture()
        warm(adapter)
        save = fake.recovery_store.save
        fake.recovery_store.save = lambda value: save(value) if value['work'] else False
        with patch.object(fake.recovery_store, 'save', wraps=fake.recovery_store.save) as persist:
            _call(adapter, 'apply_colours', frame(adapter, settings=PlaySettings(brightness=100)))
        self.assertEqual(persist.call_count, 1)
        self.assertEqual(adapter.dispatch_status().outcome, 'accepted')
        self.assertFalse(adapter.dispatch_status().cancelled)
        self.assertIsNone(adapter._epoch)
        self.assertEqual(fake.recovery_store.value['work'][0]['kind'], 'bulk')
        fake.recovery_store.save = save
        restarted = NanoleafAdapter(adapter.config, transport=fake, clock=adapter.clock,
                                    wait=adapter.clock.advance, load_credential=fake.load,
                                    reviewed_panels=(11, 12), recovery_store=fake.recovery_store,
                                    process_instance='simulated-new-process')
        restarted.tick()
        self.assertTrue(restarted.observe().ambiguous)  # state/current cannot retire pixels
        self.assertIn('bulk', restarted._epoch.kinds)

    def test_quarantine_journal_failure_does_not_reclassify_sent_work_as_not_sent(self):
        adapter, fake, _ = adapter_fixture()
        warm(adapter)
        save = fake.recovery_store.save
        fake.recovery_store.save = lambda value: save(value) if value['epoch'] is None else False
        fake.fault = 'timeout-after-write'
        self.assertRefused('ambiguous-command', lambda: _call(adapter, 'set_power', False))
        self.assertEqual(adapter.dispatch_status().outcome, 'uncertain')
        self.assertTrue(adapter.observe().ambiguous)
        self.assertEqual(len(fake.commands), 1)
        self.assertTrue(fake.recovery_store.value['work'])

    def test_clearance_journal_failure_preserves_uncertain_bulk(self):
        adapter, fake, clock, _, _, good = self.pending(bulk=True)
        clock.advance(30)
        adapter.tick()
        clock.advance(5)
        adapter._bulk_reconciler = lambda *a, **k: good.samples
        fake.recovery_store.save = lambda _: False
        _call(adapter, 'reconcile')
        self.assertTrue(adapter.observe().ambiguous)
        self.assertIn('bulk', adapter._epoch.kinds)
        self.assertTrue(adapter._work)
        fake.recovery_store.save = lambda _: True
        _call(adapter, 'reconcile')
        self.assertFalse(adapter.observe().ambiguous)

    def test_monitor_survives_reconstruction_without_old_monotonic_time(self):
        adapter, fake, _ = self.clear_by_relaxation()
        clock = ManualClock(mono=0)
        restarted = NanoleafAdapter(adapter.config, transport=fake, clock=clock,
                                    wait=clock.advance, load_credential=fake.load,
                                    reviewed_panels=(11, 12), recovery_store=fake.recovery_store)
        restarted.tick()  # load authority and health before any diagnostic read
        self.assertFalse(restarted.observe().ambiguous)
        fake.state['on']['value'] = False
        clock.advance(5)
        restarted.tick()
        self.assertTrue(restarted.observe().ambiguous)
        self.assertEqual(restarted._suspicions, 1)
        clock.advance(10)
        _call(restarted, 'reconcile')
        self.assertFalse(restarted.observe().ambiguous)

    def test_unknown_nested_recovery_fields_never_reach_a_rewrite(self):
        for cleared, locations in ((False, ((), ('work', 0), ('work', 0, 'target'), ('epoch',))),
                                   (True, (('clearance',), ('clearance', 'observed'), ('monitor',),
                                           ('monitor', 'baseline'), ('monitor', 'targets', 0)))):
            for location in locations:
                with self.subTest(cleared=cleared, location=location):
                    if cleared:
                        adapter, fake, clock = self.clear_by_relaxation()
                    else:
                        adapter, fake, clock, _, _, _ = self.pending()
                    value = fake.recovery_store.value
                    record = value
                    for key in location:
                        record = record[key]
                    record['future_field'] = {'retain': True}
                    before = deepcopy(value)
                    restarted = NanoleafAdapter(adapter.config, transport=fake, clock=clock,
                        reviewed_panels=(11, 12), recovery_store=fake.recovery_store)
                    self.assertTrue(restarted.observe().ambiguous)
                    with patch.object(fake.recovery_store, 'save', wraps=fake.recovery_store.save) as save:
                        self.assertRefused('ambiguous-command', restarted._persist)
                        restarted.tick()
                    save.assert_not_called()
                    self.assertEqual(fake.recovery_store.value, before)

    def test_unreadable_journal_requarantines_after_barrier_and_bulk_observation(self):
        for invalid in ('future_field', 'target'):
            for reject_store in (False, True):
                with self.subTest(invalid=invalid, reject_store=reject_store), tempfile.TemporaryDirectory() as directory:
                    adapter, fake, clock, _, _, _ = self.pending()
                    value = deepcopy(fake.recovery_store.value)
                    value['work'][0][invalid] = {'retain': True}
                    path = Path(directory) / 'recovery.json'
                    store = RecoveryJournal(path)
                    store.save(value)
                    before = path.read_bytes()
                    rejected = []
                    if reject_store:
                        store.reject = lambda: rejected.append(True)
                    fake.reconciliation_barrier = lambda *a, **k: True
                    observations = []
                    def bulk(epoch, **kwargs):
                        observations.append(epoch.number)
                        return tuple(Sample(f'panel:{pid}', {'hue': 240, 'sat': 100})
                                     for pid in sorted(epoch.outputs))
                    with patch.object(store, 'save', wraps=store.save) as save:
                        restarted = NanoleafAdapter(adapter.config, transport=fake, clock=clock,
                            wait=clock.advance, load_credential=fake.load, reviewed_panels=(11, 12),
                            recovery_store=store, process_instance='new-process', bulk_reconciler=bulk)
                        self.assertTrue(restarted._recovery_unreadable)
                        self.assertTrue(restarted.observe().ambiguous)
                        self.assertEqual(rejected, [True] if reject_store else [])
                        fake.current = '*Dynamic*'  # load authority without complete clearance evidence
                        clock.advance(40)
                        restarted.tick()
                        self.assertTrue(restarted.observe().ambiguous)
                        fake.current = '*Solid*'
                        epoch = restarted._epoch.number
                        self.assertRefused('ambiguous-command', lambda: _call(restarted, 'reconcile'))
                        self.assertIn(epoch, observations)  # full evidence reached the durable-clear step
                        self.assertTrue(restarted.observe().ambiguous)
                        self.assertIsNotNone(restarted._epoch)
                        self.assertGreater(restarted._epoch.number, epoch)
                        self.assertEqual(restarted._epoch.kinds, frozenset({'power', 'effect', 'bulk'}))
                        self.assertIsNone(restarted._persistence_only_epoch)
                        self.assertEqual(path.read_bytes(), before)
                        save.assert_not_called()

    def test_restore_rejects_wrong_membership_and_untrusted_command_targets(self):
        adapter, fake, clock, _, _, _ = self.pending()
        for value in (replace(adapter._epoch, outputs=frozenset({11})),):
            self.assertRefused('bad-request', lambda: NanoleafAdapter(
                adapter.config, transport=fake, clock=clock, reviewed_panels=(11, 12),
                recovery_store=fake.recovery_store, restore_quarantine=value))
        saved = deepcopy(fake.recovery_store.value)
        fake.recovery_store.value['binding'] = 'another-reviewed-binding'
        mismatched = NanoleafAdapter(adapter.config, transport=fake, clock=clock,
                                      reviewed_panels=(11, 12), recovery_store=fake.recovery_store)
        self.assertTrue(mismatched.observe().ambiguous)
        self.assertIsNone(mismatched._relax_after)
        for bad in ({'arbitrary': True}, {'on': 1}, {'pixels': [[11, 0, 0, 0]]}):
            fake.recovery_store.value = deepcopy(saved)
            fake.recovery_store.value['work'][0]['target'] = bad
            restarted = NanoleafAdapter(adapter.config, transport=fake, clock=clock,
                                        reviewed_panels=(11, 12), recovery_store=fake.recovery_store)
            self.assertTrue(restarted.observe().ambiguous)
            self.assertIsNone(restarted._relax_after)


class RoundSevenRegressions(ErrorAssertions, unittest.TestCase):
    pending = RecoveryTests.pending
    clear_by_relaxation = RecoveryTests.clear_by_relaxation

    def suspect(self):
        adapter, fake, clock = self.clear_by_relaxation()
        fake.state['on']['value'] = False
        clock.advance(5)
        adapter.tick()
        self.assertTrue(adapter.observe().ambiguous)
        return adapter, fake, clock

    def test_50ms_budget_refuses_before_sending_to_100ms_device(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        receipt = clock().mono
        clock.advance(2.95)
        begin = fake.begin_request
        def delayed(*args, **kwargs):
            begin(*args, **kwargs)
            pending = PendingReply(clock)
            ready = clock().mono + .1
            def wait(timeout):
                clock.advance(min(timeout, max(0, ready - clock().mono)))
                return HTTPReply(204, controller_response=True) if clock().mono >= ready else None
            pending.wait = wait
            return pending
        fake.begin_request = delayed
        with patch.object(fake, 'begin_request', wraps=delayed) as sent:
            self.assertRefused('deadline-exceeded', lambda: _call(adapter, 'set_power', False, received_at=receipt))
        sent.assert_not_called()
        self.assertEqual(adapter.dispatch_status().outcome, 'not-sent')
        self.assertFalse(adapter.observe().ambiguous)
        self.assertEqual(fake.commands, [])

    def test_response_allowance_includes_rate_wait_and_durable_marker(self):
        for delay_at in ('rate', 'journal'):
            adapter, fake, clock = adapter_fixture()
            warm(adapter)
            clock.advance(.5)
            if delay_at == 'rate':
                adapter._lane._http = clock().mono + 2.01
            else:
                save = fake.recovery_store.save
                def slow_save(value):
                    result = save(value)
                    clock.advance(2.01)
                    return result
                fake.recovery_store.save = slow_save
            self.assertRefused('deadline-exceeded', lambda: _call(adapter, 'set_power', False))
            self.assertEqual(adapter.dispatch_status().outcome, 'not-sent')
            self.assertEqual(fake.commands, [])
            self.assertFalse(adapter.observe().ambiguous)

    def test_exact_reviewed_response_allowance_is_admitted(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        receipt = clock().mono
        clock.advance(3 - MIN_RESPONSE_ALLOWANCE)
        _call(adapter, 'set_power', False, received_at=receipt)
        self.assertEqual(adapter.dispatch_status().outcome, 'accepted')
        self.assertEqual(len(fake.commands), 1)

    def test_default_layout_is_revalidated_after_durable_marker(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        clock.advance(899.9)
        _call(adapter, 'refresh', 'health')
        _call(adapter, 'refresh', 'layout')
        # Move only this cache's successful observation to the age boundary.
        adapter._layout = replace(adapter._layout,
                                  observed=replace(clock(), mono=clock().mono - 899.9))
        save = fake.recovery_store.save
        def delayed(value):
            result = save(value)
            clock.advance(.2)
            return result
        fake.recovery_store.save = delayed
        self.assertRefused('cache-stale', lambda: _call(adapter, 'set_power', True, colour={'hue': 0, 'sat': 100}))
        self.assertEqual(adapter.dispatch_status().outcome, 'not-sent')
        self.assertEqual(fake.commands, [])

    def test_off_can_use_free_lane_when_scheduler_stalls_but_health_still_expires(self):
        for age in (6, 15, 29, 30.001):
            adapter, fake, clock = adapter_fixture()
            warm(adapter)
            health = adapter.observe().direct_health
            clock.advance(age - clock().mono)
            if age <= 30:
                _call(adapter, 'set_power', False)
                self.assertEqual(fake.commands[-1].operation, 'off')
            else:
                self.assertRefused('device-unreachable', lambda: _call(adapter, 'set_power', False))
                self.assertEqual(fake.commands, [])
            self.assertEqual(adapter.observe().direct_health, health)

    def test_dynamic_selector_is_unknown_then_known_takeover_cancels(self):
        for surface in ('current', 'effect-list'):
            adapter, fake, _ = adapter_fixture()
            warm(adapter)
            _call(adapter, 'apply_colours', frame(adapter))
            generation = adapter._generation
            before = list(fake.commands)
            fake.current = '*Dynamic*'
            _call(adapter, 'refresh', surface)
            self.assertEqual(adapter._generation, generation)
            self.assertIsNotNone(adapter.read_frame()['frame'])
            self.assertEqual(adapter.read_effects().reason, 'unknown-current')
            _call(adapter, 'refresh', 'current')
            self.assertEqual(adapter._generation, generation)
            fake.current = 'Second'
            _call(adapter, 'refresh', 'current')
            self.assertGreater(adapter._generation, generation)
            self.assertIsNone(adapter.read_frame()['frame'])
            self.assertEqual(fake.commands, before)

    def test_new_process_pending_write_waits_five_seconds_and_full_observation(self):
        adapter, fake, clock, _, _, _ = self.pending()
        new_clock = ManualClock(wall=clock().wall, mono=0)
        restarted = NanoleafAdapter(adapter.config, transport=fake, clock=new_clock,
                                    wait=new_clock.advance, load_credential=fake.load,
                                    reviewed_panels=(11, 12), recovery_store=fake.recovery_store,
                                    process_instance='simulated-new-process')
        writes, reads = list(fake.commands), list(fake.requests)
        restarted.tick()
        new_clock.advance(4.999)
        _call(restarted, 'reconcile')
        self.assertTrue(restarted.observe().ambiguous)
        self.assertEqual(fake.requests, reads)
        new_clock.advance(.001)
        fake.state.pop('hue')
        _call(restarted, 'reconcile')
        self.assertTrue(restarted.observe().ambiguous)
        fake.state['hue'] = {'value': 0}
        _call(restarted, 'reconcile')
        self.assertFalse(restarted.observe().ambiguous)
        self.assertEqual(restarted._reconciled['clearance'], 'cleared by relaxation')
        self.assertIsNone(restarted.read_frame()['frame'])
        self.assertEqual(fake.commands, writes)
        fake.begin_request = lambda m, r, **k: CompletedRequest(lambda: fake.request(m, r, **k))
        _call(restarted, 'set_power', False)
        self.assertEqual(len(fake.commands), len(writes) + 1)

    def test_new_process_cannot_infer_abortive_close_from_unreviewed_transport(self):
        adapter, fake, clock, _, _, _ = self.pending()
        fake.recovery_capable = False
        restarted = NanoleafAdapter(adapter.config, transport=fake, clock=clock,
                                    wait=clock.advance, load_credential=fake.load,
                                    reviewed_panels=(11, 12), recovery_store=fake.recovery_store,
                                    process_instance='simulated-new-process')
        clock.advance(60)
        restarted.tick()
        self.assertTrue(restarted.observe().ambiguous)
        self.assertIsNone(restarted._relax_after)

    def test_lifecycle_handoff_preserves_bulk_requirements_and_binding(self):
        adapter, fake, clock, _, _, _ = self.pending()
        epoch = replace(adapter._epoch, kinds=frozenset({'bulk'}))
        restarted = NanoleafAdapter(adapter.config, transport=fake, clock=clock,
                                    wait=clock.advance, load_credential=fake.load,
                                    reviewed_panels=(11, 12), recovery_store=fake.recovery_store,
                                    restore_quarantine=epoch, process_instance='new-process')
        clock.advance(5)
        restarted.tick()
        self.assertTrue(restarted.observe().ambiguous)
        self.assertIn('bulk', restarted._epoch.kinds)
        self.assertRefused('bad-request', lambda: NanoleafAdapter(
            adapter.config, transport=fake, clock=clock, reviewed_panels=(11, 12),
            restore_quarantine=replace(epoch, binding=('another-binding',))))

    def test_legacy_pending_marker_recovers_at_upgrade_without_manual_clearance(self):
        adapter, fake, clock, _, _, _ = self.pending()
        saved = fake.recovery_store.value
        # Exact a0f7c87 writer shape, including the old binding formula.
        fake.recovery_store.value = dict(version=1,
            binding=revision([asdict(adapter.config), 'direct', sorted(adapter._reviewed)]),
            ordinal=saved['ordinal'], epoch_number=saved['epoch_number'], disabled=False,
            clearance=None, epoch=deepcopy(saved['epoch']), work=deepcopy(saved['work']), monitor=None)
        restarted_clock = ManualClock(wall=clock().wall, mono=0)
        restarted = NanoleafAdapter(adapter.config, transport=fake, clock=restarted_clock,
                                    wait=restarted_clock.advance, load_credential=fake.load,
                                    reviewed_panels=(11, 12), recovery_store=fake.recovery_store)
        self.assertFalse(restarted._recovery_unreadable)
        restarted.tick()
        self.assertTrue(restarted.observe().ambiguous)
        restarted_clock.advance(5)
        restarted.tick()
        self.assertFalse(restarted.observe().ambiguous)
        self.assertEqual(fake.recovery_store.value['version'], 2)
        self.assertEqual(fake.recovery_store.value['binding'], restarted._recovery_binding())
        self.assertIsNone(fake.recovery_store.value['epoch'])
        self.assertEqual(fake.recovery_store.value['work'], [])
        self.assertNotIn('disabled', fake.recovery_store.value)

    def test_failed_older_clearance_cannot_replace_newer_epoch_window(self):
        adapter, fake, clock, _, _, _ = self.pending()
        clock.advance(30)
        adapter.tick()
        clock.advance(5)
        old_epoch = adapter._epoch.number
        newer = []
        def fail_clearance(value):
            with adapter._lock:
                adapter._start_quarantine(dict(components=[], kinds={'power'}, cancelled=False))
                adapter._relax_after = clock().mono + 40
                newer.append((adapter._epoch.number, adapter._relax_after))
            return False
        fake.recovery_store.save = fail_clearance
        _call(adapter, 'reconcile')
        self.assertEqual(len(newer), 1)
        self.assertGreater(newer[0][0], old_epoch)
        self.assertEqual((adapter._epoch.number, adapter._relax_after), newer[0])
        self.assertTrue(adapter.observe().ambiguous)

    def test_suspicion_waits_new_window_then_unchanged_state_never_repeats(self):
        adapter, fake, clock = self.suspect()
        self.assertEqual(adapter._suspicions, 1)
        self.assertEqual(adapter._relax_after, adapter._last_suspicion_mono + 10)
        self.assertEqual(adapter._monitor['baseline']['on'], False)
        self.assertEqual(adapter._monitor['targets'], [])
        writes, epoch = list(fake.commands), adapter._epoch.number
        before = list(fake.requests)
        clock.advance(adapter._relax_after - clock().mono - .001)
        _call(adapter, 'reconcile')
        self.assertTrue(adapter.observe().ambiguous)
        self.assertEqual(fake.requests, before)
        clock.advance(.001)
        _call(adapter, 'reconcile')
        self.assertFalse(adapter.observe().ambiguous)
        for _ in range(3):
            clock.advance(5)
            adapter.tick()
            self.assertFalse(adapter.observe().ambiguous)
        self.assertEqual(adapter._suspicions, 1)
        self.assertEqual(adapter._epoch_number, epoch)
        self.assertEqual(fake.commands, writes)
        self.assertIsNone(adapter.read_frame()['frame'])
        fake.begin_request = lambda m, r, **k: CompletedRequest(lambda: fake.request(m, r, **k))
        _call(adapter, 'apply_colours', frame(adapter), intent_on=True)
        self.assertIsNotNone(adapter.read_frame()['frame'])

    def test_running_suspicion_records_foreign_none_without_look(self):
        adapter, fake, clock = self.clear_by_relaxation()
        playback = {'running': True, 'last_end': None}
        ends = []
        def ended(generation, end):
            self.assertFalse(adapter._lock._mutex._is_owned())
            playback.update(running=False, last_end=end)
            ends.append(generation)
        adapter._end_playback = ended
        fake.begin_request = lambda m, r, **k: CompletedRequest(lambda: fake.request(m, r, **k))
        _call(adapter, 'apply_colours', frame(adapter))
        writes = list(fake.commands)
        fake.state['on']['value'] = False
        clock.advance(5)
        adapter.tick()
        self.assertFalse(playback['running'])
        self.assertEqual({k: playback['last_end'][k] for k in ('reason', 'look')},
                         {'reason': 'foreign', 'look': 'none'})
        self.assertEqual(len(ends), 1)
        self.assertTrue(adapter.observe().ambiguous)
        self.assertEqual(fake.commands, writes)

    def test_further_transition_during_window_creates_new_epoch_and_deadline(self):
        adapter, fake, clock = self.clear_by_relaxation()
        adapter._monitor['targets'].append({'on': True, 'effect': 'Second'})
        fake.state['on']['value'] = False
        clock.advance(5)
        adapter.tick()
        old_epoch, old_deadline = adapter._epoch.number, adapter._relax_after
        fake.state['on']['value'], fake.current = True, 'Second'
        clock.advance(5)
        adapter.tick()
        self.assertEqual(adapter._suspicions, 2)
        self.assertGreater(adapter._epoch.number, old_epoch)
        self.assertEqual(adapter._relax_after, adapter._last_suspicion_mono + 20)
        clock.advance(max(0, old_deadline - clock().mono))
        _call(adapter, 'reconcile')
        self.assertTrue(adapter.observe().ambiguous)

    def test_suspicion_epoch_counter_baseline_and_backoff_survive_restart(self):
        adapter, fake, clock = self.suspect()
        epoch, last = adapter._epoch.number, adapter._last_suspicion
        restarted_clock = ManualClock(wall=clock().wall + 2, mono=0)
        restarted = NanoleafAdapter(adapter.config, transport=fake, clock=restarted_clock,
                                    wait=restarted_clock.advance, load_credential=fake.load,
                                    reviewed_panels=(11, 12), recovery_store=fake.recovery_store,
                                    process_instance='simulated-new-process')
        self.assertEqual(restarted._epoch.number, epoch)
        self.assertEqual(restarted._suspicions, 1)
        self.assertEqual(restarted._last_suspicion, last)
        self.assertEqual(restarted._relax_after, 10)
        self.assertEqual(restarted._monitor['targets'], [])
        restarted_clock.advance(10)
        restarted.tick()
        self.assertFalse(restarted.observe().ambiguous)
        restarted_clock.advance(5)
        restarted.tick()
        self.assertFalse(restarted.observe().ambiguous)
        self.assertEqual(restarted._suspicions, 1)

    def test_backoff_cap_and_24_hour_reset_use_fresh_monotonic_time(self):
        adapter, fake, clock = self.suspect()
        for k, expected in ((1, 10), (2, 20), (6, 320), (7, 600), (100, 600)):
            adapter._suspicions = k
            self.assertEqual(adapter._suspicion_window(), expected)
        with patch('service.adapters.nanoleaf.RELAXATION_WINDOW', 900):
            self.assertEqual(adapter._suspicion_window(), 900)
        adapter._suspicions = 1
        clock.advance(86400 - (clock().mono - adapter._last_suspicion_mono) - .001)
        adapter._reset_suspicions()
        self.assertEqual(adapter._suspicions, 1)
        clock.advance(.001)
        adapter.tick()
        self.assertEqual(adapter._suspicions, 0)
        self.assertEqual(fake.recovery_store.value['suspicions'], 0)

    def test_backwards_wall_clock_at_restart_counts_as_fresh_suspicion(self):
        adapter, fake, clock = self.suspect()
        new_clock = ManualClock(wall=adapter._last_suspicion - 100, mono=0)
        restarted = NanoleafAdapter(adapter.config, transport=fake, clock=new_clock,
                                    wait=new_clock.advance, reviewed_panels=(11, 12),
                                    recovery_store=fake.recovery_store, process_instance='new-process')
        self.assertEqual(restarted._suspicions, 1)
        self.assertEqual(restarted._last_suspicion_mono, 0)
        self.assertEqual(restarted._relax_after, 10)

    def test_forward_wall_jump_at_restart_does_not_reset_backoff(self):
        adapter, fake, _ = self.suspect()
        new_clock = ManualClock(wall=adapter._last_suspicion + 172800, mono=0)
        restarted = NanoleafAdapter(adapter.config, transport=fake, clock=new_clock,
                                    wait=new_clock.advance, reviewed_panels=(11, 12),
                                    recovery_store=fake.recovery_store, process_instance='new-process')
        self.assertEqual(restarted._suspicions, 1)
        self.assertEqual(restarted._last_suspicion_mono, 0)
        new_clock.advance(86399.999)
        restarted._reset_suspicions()
        self.assertEqual(restarted._suspicions, 1)
        new_clock.advance(.001)
        restarted._reset_suspicions()
        self.assertEqual(restarted._suspicions, 0)

    def test_suspicion_journal_and_log_are_bounded_and_value_free(self):
        adapter, fake, clock = self.clear_by_relaxation()
        entries = []
        adapter._recovery_sink = entries.append
        adapter._recovery_events = [dict(code='nanoleaf-suspected-late-write', light='panels', k=1, epoch=1)
                                    for _ in range(32)]
        fake.state['on']['value'] = False
        clock.advance(5)
        adapter.tick()
        self.assertEqual(entries, [dict(code='nanoleaf-suspected-late-write', light='panels',
                                       k=1, epoch=adapter._epoch.number)])
        saved = fake.recovery_store.value
        self.assertEqual(len(saved['events']), 32)
        self.assertEqual(saved['events'][-1], entries[-1])
        self.assertNotIn(fake.load().decode(), json.dumps(saved))

    def test_monitor_includes_exact_600_second_boundary(self):
        adapter, fake, clock = self.clear_by_relaxation()
        clock.advance(adapter._monitor['until'] - clock().mono)
        before = len(fake.requests)
        adapter._diagnose()
        self.assertIsNotNone(adapter._monitor)
        self.assertGreater(len(fake.requests), before)
        before = list(fake.requests)
        clock.advance(.001)
        adapter._diagnose()
        self.assertIsNone(adapter._monitor)
        self.assertEqual(fake.requests, before)


class RoundEightRegressions(ErrorAssertions, unittest.TestCase):
    pending = RecoveryTests.pending
    clear_by_relaxation = RecoveryTests.clear_by_relaxation

    def test_idle_tick_retires_acknowledged_marker_once(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        _call(adapter, 'set_power', False)
        self.assertTrue(fake.recovery_store.value['work'])
        with patch.object(fake.recovery_store, 'save', wraps=fake.recovery_store.save) as save:
            adapter.tick()
            self.assertEqual(save.call_count, 0)
            clock.advance(3)
            adapter.tick()
            self.assertEqual(fake.recovery_store.value['work'], [])
            self.assertEqual(save.call_count, 1)
            adapter.tick()
            self.assertEqual(save.call_count, 1)

    def test_retirement_failure_keeps_durable_marker_and_blocks_output(self):
        for flush in ('tick', 'close'):
            with self.subTest(flush=flush):
                adapter, fake, clock = adapter_fixture()
                warm(adapter)
                _call(adapter, 'set_power', False)
                marker = deepcopy(fake.recovery_store.value)
                fake.recovery_store.save = lambda _: False
                if flush == 'tick':
                    clock.advance(3)
                    self.assertIsNone(adapter.tick())
                else:
                    self.assertRefused('ambiguous-command', adapter.close)
                self.assertEqual(fake.recovery_store.value, marker)
                self.assertTrue(adapter.observe().ambiguous)
                self.assertEqual(len(fake.commands), 1)

    def test_close_flushes_acknowledged_marker_and_fences_controls(self):
        adapter, fake, _ = adapter_fixture()
        warm(adapter)
        _call(adapter, 'set_power', False)
        self.assertTrue(fake.recovery_store.value['work'])
        adapter.close()
        self.assertEqual(fake.recovery_store.value['work'], [])
        self.assertIsNone(fake.recovery_store.value['monitor'])
        self.assertRefused('deadline-exceeded', lambda: _call(adapter, 'set_power', True))
        self.assertEqual(len(fake.commands), 1)

    def test_idle_flush_never_discards_an_inflight_dispatch(self):
        adapter, fake, clock, pending, _, _ = self.pending()
        marker = deepcopy(fake.recovery_store.value['work'])
        clock.advance(1)
        adapter.tick()
        self.assertEqual(fake.recovery_store.value['work'], marker)
        self.assertEqual(pending.aborts, [])
        self.assertTrue(adapter.observe().ambiguous)

    def test_late_acknowledgement_retires_without_seeding_monitor(self):
        adapter, fake, clock, pending, _, _ = self.pending(
            evidence=AbortEvidence(False, True, True, True))
        pending.reply = HTTPReply(204, controller_response=True)
        adapter.tick()
        self.assertEqual(adapter.dispatch_status().outcome, 'accepted')
        self.assertEqual(fake.recovery_store.value['work'], [])
        self.assertTrue(adapter.observe().ambiguous)
        clock.advance(5)
        _call(adapter, 'reconcile')
        self.assertFalse(adapter.observe().ambiguous)
        self.assertEqual(adapter._monitor['targets'], [])

    def test_late_known_reply_still_requires_verified_closure(self):
        for field in ('wrappers_closed', 'descriptor_closed', 'never_reused'):
            with self.subTest(field=field):
                evidence = replace(AbortEvidence(False, True, True, True), **{field: False})
                adapter, fake, clock, pending, _, _ = self.pending(evidence=evidence)
                pending.reply = HTTPReply(204, controller_response=True)
                adapter.tick()
                self.assertEqual(fake.recovery_store.value['work'], [])
                self.assertIsNone(adapter._relax_after)
                self.assertEqual(adapter._close_through, 0)
                clock.advance(600)
                _call(adapter, 'reconcile')
                self.assertTrue(adapter.observe().ambiguous)

    def test_real_journal_clean_close_and_idle_flush_survive_process_exit(self):
        script = '''
import os, sys
sys.path.insert(0, 'tests')
from service.adapters.base import AdapterError
from service.adapters.nanoleaf import RecoveryJournal
from test_adapter_nanoleaf import adapter_fixture, warm, _call
a, fake, clock = adapter_fixture(recovery_store=RecoveryJournal(sys.argv[1]))
warm(a)
if sys.argv[2] == 'uncertain':
    fake.fault = 'timeout-after-write'
result = _call(a, 'set_power', False)
assert result.error == ('ambiguous-command' if sys.argv[2] == 'uncertain' else None)
if sys.argv[2] == 'close':
    a.close()
elif sys.argv[2] == 'idle':
    clock.advance(3)
    a.tick()
os._exit(0)  # no Python cleanup can make retirement durable for this test
'''
        for mode in ('close', 'idle', 'unretired', 'uncertain'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'recovery.json'
                result = subprocess.run([sys.executable, '-B', '-c', script, str(path), mode],
                                        capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr.decode())
                journal = RecoveryJournal(path)
                adapter, fake, clock = adapter_fixture(recovery_store=journal)
                fake.reconciliation_barrier = None
                if mode in ('unretired', 'uncertain'):
                    self.assertTrue(journal.load()['work'])
                    self.assertTrue(adapter.observe().ambiguous)
                    self.assertEqual(adapter._close_through, adapter._ordinal)
                    continue
                self.assertEqual(journal.load()['work'], [])
                self.assertIsNone(adapter._epoch)
                self.assertIsNone(adapter._monitor)
                warm(adapter)
                _call(adapter, 'play_effect', adapter.read_effects().items[0].id, PlaySettings())
                fake.state['on']['value'] = False
                for _ in range(12):
                    clock.advance(1)
                    adapter.tick()
                self.assertEqual(adapter._suspicions, 0)
                self.assertEqual(adapter._recovery_events, [])
                self.assertIsNone(adapter._monitor)
                self.assertFalse(adapter.observe().ambiguous)

    def test_journal_lock_survives_replacement_and_object_collection_until_exit(self):
        script = '''
import gc, sys
from service.adapters.nanoleaf import RecoveryJournal
journal = RecoveryJournal(sys.argv[1])
journal.save({'test': 'first replacement'})
journal.save({'test': 'second replacement'})
del journal
gc.collect()
print('ready', flush=True)
sys.stdin.read()
'''
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'recovery.json'
            owner = subprocess.Popen([sys.executable, '-B', '-c', script, str(path)],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            ready, lines = threading.Event(), []
            def read_ready():
                lines.append(owner.stdout.readline())
                ready.set()
            reader = threading.Thread(target=read_ready, daemon=True)
            reader.start()
            try:
                self.assertTrue(ready.wait(5), 'owner readiness stalled')
                self.assertEqual(lines, [b'ready\n'])
                self.assertRefused('ambiguous-command', lambda: RecoveryJournal(path))
                owner.communicate(timeout=5)
                self.assertEqual(owner.returncode, 0)
                journal = RecoveryJournal(path)
                self.assertEqual(journal.load(), {'test': 'second replacement'})
                self.assertRefused('ambiguous-command', lambda: RecoveryJournal(path))
            finally:
                if owner.poll() is None:
                    owner.kill()
                    owner.communicate(timeout=5)
                reader.join(5)

    def test_different_process_rejects_journal_binding_before_restart_closure(self):
        adapter, fake, clock, _, _, _ = self.pending()
        fake.recovery_store.value['binding'] = 'another-reviewed-binding'
        restarted = NanoleafAdapter(adapter.config, transport=fake, clock=clock,
                                    load_credential=fake.load, wait=clock.advance,
                                    reviewed_panels=(11, 12), recovery_store=fake.recovery_store,
                                    process_instance='simulated-new-process')
        self.assertTrue(restarted.observe().ambiguous)
        self.assertIsNone(restarted._relax_after)
        self.assertEqual(restarted._close_through, 0)
        clock.advance(600)
        restarted.tick()
        self.assertTrue(restarted.observe().ambiguous)
        self.assertEqual(restarted._work, {})

    def test_tick_diagnostics_detect_transition_despite_staggered_routine_polls(self):
        adapter, fake, clock = self.clear_by_relaxation()
        entries = []
        adapter._recovery_sink = entries.append
        clock.advance(2)
        _call(adapter, 'refresh', 'current')
        self.assertNotEqual(adapter._attempted['current'], adapter._attempted['health'])
        start = clock().mono
        # Drive only the public scheduler, with a genuine uncertain off marker.
        while clock().mono < start + 287:
            clock.advance(1)
            adapter.tick()
        fake.state['on']['value'] = False
        for _ in range(6):
            clock.advance(1)
            adapter.tick()
        self.assertEqual(adapter._suspicions, 1)
        self.assertEqual(len(entries), 1)
        self.assertTrue(adapter.observe().ambiguous)
        self.assertEqual(adapter._reconciled['violation'], 'suspected late-write violation')

    def test_baseline_match_is_not_a_new_transition_with_unconsumed_target(self):
        adapter, fake, clock = self.clear_by_relaxation()
        adapter._monitor['targets'] = [{'on': True}]
        adapter._intent = {'on': False}
        self.assertTrue(adapter._monitor['baseline']['on'])
        self.assertTrue(fake.state['on']['value'])
        clock.advance(5)
        adapter.tick()
        self.assertEqual(adapter._suspicions, 0)
        self.assertEqual(adapter._monitor['targets'], [{'on': True}])
        self.assertFalse(adapter.observe().ambiguous)

    def test_pixel_only_suspicion_ends_running_playback_without_r4_takeover(self):
        adapter, fake, clock = self.clear_by_relaxation()
        fake.begin_request = lambda m, r, **k: CompletedRequest(lambda: fake.request(m, r, **k))
        _call(adapter, 'apply_colours', frame(adapter))
        # Power, brightness and selector still match the running light. Only
        # the reviewed per-panel provider sees the old pixels return.
        target = [[11, 0, 0, 255], [12, 0, 0, 255]]
        adapter._monitor['targets'] = [{'pixels': target}]
        adapter._monitor['baseline'] = deepcopy(adapter._intent)
        samples = tuple(Sample(f'panel:{row[0]}', {'hue': 240, 'sat': 100}) for row in target)
        adapter._bulk_reconciler = lambda *a, **k: samples
        ends = []
        def ended(generation, end):
            self.assertFalse(adapter._lock._mutex._is_owned())
            ends.append(end)
        adapter._end_playback = ended
        writes = list(fake.commands)
        clock.advance(5)
        adapter.tick()
        self.assertEqual(adapter._suspicions, 1)
        self.assertTrue(adapter.observe().ambiguous)
        self.assertEqual(len(ends), 1)
        self.assertEqual((ends[0]['reason'], ends[0]['look']), ('foreign', 'none'))
        self.assertIsNone(adapter._run_brightness)
        self.assertEqual(fake.commands, writes)

    def test_monitor_duration_is_exactly_600_seconds_on_clearance_and_restore(self):
        adapter, fake, clock = self.clear_by_relaxation()
        self.assertEqual(adapter._monitor['until'] - clock().mono, 600)
        fresh = ManualClock(mono=0)
        restarted = NanoleafAdapter(adapter.config, transport=fake, clock=fresh,
                                    reviewed_panels=(11, 12), recovery_store=fake.recovery_store)
        self.assertEqual(restarted._monitor['until'], 600)
        clock.advance(599)
        adapter.tick()
        self.assertIsNotNone(adapter._monitor)
        clock.advance(1.001)
        adapter.tick()
        self.assertIsNone(adapter._monitor)

    def test_uniform_capability_does_not_require_spatial_orientation(self):
        adapter, _, _ = adapter_fixture(irregular=True)
        warm(adapter)
        self.assertEqual(adapter.read_layout().reason, 'orientation-unconfirmed')
        self.assertFalse(adapter.capabilities().spatial)
        self.assertTrue(adapter.capabilities().colour)


class SocketTransportTests(unittest.TestCase):
    class Wire:
        def __init__(self, response=b'HTTP/1.1 204 No Content\r\n\r\n', *, block_at_eof=False):
            self.response, self.closed, self.calls = response, False, []
            self.call_threads = []
            self.block_at_eof = block_at_eof
            self.receiving, self.release = threading.Event(), threading.Event()
            self.shutdown_done = threading.Event()
        def setsockopt(self, level, option, value):
            self.calls.append(('linger', level, option, value))
        def getsockopt(self, *args):
            return struct.pack('ii', 1, 0)
        def settimeout(self, value):
            self.calls.append(('timeout', value))
        def connect(self, address):
            self.calls.append(('connect', address))
        def sendall(self, value):
            self.calls.append(('send', value))
        def recv(self, size):
            if self.response is None or self.block_at_eof and not self.response:
                self.receiving.set()
                if not self.release.wait(2):
                    raise AssertionError('test barrier')
                return b''
            value, self.response = self.response[:size], self.response[size:]
            return value
        def shutdown(self, how):
            self.calls.append(('shutdown', how))
            self.call_threads.append(('shutdown', threading.current_thread()))
            self.release.set()
            self.shutdown_done.set()
        def close(self):
            self.calls.append(('close',))
            self.call_threads.append(('close', threading.current_thread()))
            self.closed = True
        def fileno(self):
            return -1 if self.closed else 42

    def begin(self, transport):
        return transport.begin_request('PUT', '/state', credential=b'synthetic-only',
                                       body={'on': {'value': False}}, timeout=33, is_current=lambda: True)

    def test_linger_at_socket_open_no_wrappers_no_retries_no_reuse(self):
        transport = SocketHTTPTransport()
        first, second = self.Wire(), self.Wire()
        with patch('service.adapters.nanoleaf.socket.socket', side_effect=[first, second]) as factory:
            for wire in (first, second):
                pending = self.begin(transport)
                self.assertEqual(pending.wait(2).status, 204)
                evidence = pending.abort()
                self.assertFalse(evidence.linger_zero)
                self.assertFalse(evidence.verified)  # normal FIN is not abort evidence
                self.assertTrue(evidence.descriptor_closed)
                self.assertTrue(evidence.wrappers_closed)
                self.assertTrue(evidence.never_reused)
                self.assertFalse(evidence.fallback_close)
                names = [row[0] for row in wire.calls]
                self.assertEqual(names, ['linger', 'timeout', 'connect', 'send', 'linger', 'close'])
                self.assertEqual(wire.calls[0][1:], (socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0)))
                self.assertEqual(wire.calls[-2:], [('linger', socket.SOL_SOCKET, socket.SO_LINGER,
                                                   struct.pack('ii', 0, 0)), ('close',)])
                self.assertEqual(wire.call_threads, [('close', pending._thread)])
            self.assertEqual(factory.call_count, 2)

    def test_abort_closes_descriptor_while_response_is_outstanding(self):
        for response in (None, b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{'):
            with self.subTest(response=response):
                wire = self.Wire(response, block_at_eof=True)
                with patch('service.adapters.nanoleaf.socket.socket', return_value=wire):
                    pending = self.begin(SocketHTTPTransport())
                    self.assertTrue(wire.receiving.wait(2))
                    self.assertIsNone(pending.wait(0))
                    evidence = pending.abort()
                    self.assertTrue(evidence.verified)
                    self.assertFalse(evidence.fallback_close)
                    self.assertEqual(wire.fileno(), -1)
                    self.assertTrue(pending._done.is_set())
                    self.assertTrue(pending.abort().verified)
                    self.assertEqual(wire.calls[-2:], [('shutdown', socket.SHUT_RD), ('close',)])
                    self.assertEqual(wire.call_threads, [('shutdown', threading.current_thread()),
                                                         ('close', pending._thread)])
                    self.assertEqual([row[0] for row in wire.calls].count('shutdown'), 1)
                    self.assertEqual([row[0] for row in wire.calls].count('close'), 1)

    def test_abort_winning_valid_reply_race_keeps_zero_linger(self):
        wire = self.Wire()
        validating, resume, outcomes = threading.Event(), threading.Event(), []
        classify = NanoleafAdapter._classify
        def delayed_validation(*args):
            validating.set()
            if not resume.wait(2):
                raise AssertionError('test barrier')
            return classify(*args)
        with patch('service.adapters.nanoleaf.socket.socket', return_value=wire), \
                patch.object(NanoleafAdapter, '_classify', side_effect=delayed_validation):
            pending = self.begin(SocketHTTPTransport())
            self.assertTrue(validating.wait(2))
            aborter = threading.Thread(target=lambda: outcomes.append(pending.abort()))
            aborter.start()
            try:
                self.assertTrue(wire.shutdown_done.wait(2))
            finally:
                resume.set()
                aborter.join(2)
                pending._thread.join(2)
            self.assertFalse(aborter.is_alive())
            self.assertFalse(pending._thread.is_alive())
            self.assertEqual(len(outcomes), 1)
            self.assertTrue(outcomes[0].verified)
            self.assertEqual([r for r in wire.calls if r[0] == 'linger'],
                             [('linger', socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))])

    def test_complete_but_uncertain_write_replies_keep_abortive_close(self):
        for response in (
            b'HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n',
            b'HTTP/1.1 500 Error\r\nContent-Length: 0\r\n\r\n',
            b'HTTP/1.1 429 Rate Limited\r\nContent-Length: 0\r\n\r\n',
        ):
            with self.subTest(response=response):
                wire = self.Wire(response)
                with patch('service.adapters.nanoleaf.socket.socket', return_value=wire):
                    pending = self.begin(SocketHTTPTransport())
                    self.assertIsNotNone(pending.wait(2))
                    self.assertTrue(pending.abort().verified)
                    self.assertEqual([r for r in wire.calls if r[0] == 'linger'],
                                     [('linger', socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))])

    def test_abort_before_recv_keeps_descriptor_open_until_request_thread_closes(self):
        wire = self.Wire(None)
        resume, waiting = threading.Event(), threading.Event()
        original_recv = wire.recv
        def delayed_recv(size):
            wire.receiving.set()
            if not resume.wait(2):
                raise AssertionError('test barrier')
            if wire.closed:
                raise AssertionError('descriptor closed before recv')
            return original_recv(size)
        with patch('service.adapters.nanoleaf.socket.socket', return_value=wire), \
                patch.object(wire, 'recv', side_effect=delayed_recv):
            pending = self.begin(SocketHTTPTransport())
            self.assertTrue(wire.receiving.wait(2))
            done_wait, outcomes = pending._done.wait, []
            def wait_for_request(timeout):
                waiting.set()
                return done_wait(2)  # stall guard; production bound is asserted below
            aborter = threading.Thread(target=lambda: outcomes.append(pending.abort()))
            with patch.object(pending._done, 'wait', side_effect=wait_for_request) as wait:
                aborter.start()
                try:
                    self.assertTrue(waiting.wait(2))
                    self.assertTrue(wire.shutdown_done.is_set())
                    self.assertFalse(wire.closed)
                    self.assertFalse(pending._done.is_set())
                    unlocked = pending._mutex.acquire(blocking=False)
                    if unlocked:
                        pending._mutex.release()
                    self.assertTrue(unlocked, 'abort must wait outside the mutex')
                finally:
                    resume.set()
                    wire.release.set()
                    aborter.join(2)
                    pending._thread.join(2)
                self.assertFalse(aborter.is_alive())
                self.assertFalse(pending._thread.is_alive())
                wait.assert_called_once_with(1)
            self.assertEqual(len(outcomes), 1)
            self.assertTrue(outcomes[0].verified)
            self.assertFalse(outcomes[0].fallback_close)
            self.assertEqual(wire.calls[-2:], [('shutdown', socket.SHUT_RD), ('close',)])
            self.assertEqual(wire.call_threads, [('shutdown', aborter), ('close', pending._thread)])

    def test_abort_falls_back_only_after_bound_and_reports_actual_close(self):
        wire, resume = self.Wire(None), threading.Event()
        def stalled_recv(size):
            wire.receiving.set()
            if not resume.wait(2):
                raise AssertionError('test barrier')
            return b''
        with patch('service.adapters.nanoleaf.socket.socket', return_value=wire), \
                patch.object(wire, 'recv', side_effect=stalled_recv):
            pending = self.begin(SocketHTTPTransport())
            self.assertTrue(wire.receiving.wait(2))
            def bound_expired(timeout):
                self.assertTrue(wire.shutdown_done.is_set())
                self.assertFalse(wire.closed, 'fallback cannot close before the wait')
                unlocked = pending._mutex.acquire(blocking=False)
                if unlocked:
                    pending._mutex.release()
                self.assertTrue(unlocked)
                return False
            try:
                with patch.object(pending._done, 'wait', side_effect=bound_expired) as wait:
                    evidence = pending.abort()
                    wait.assert_called_once_with(1)
                self.assertTrue(evidence.fallback_close)
                self.assertTrue(evidence.verified)
                self.assertEqual(wire.fileno(), -1)
                self.assertFalse(pending._done.is_set())
                self.assertEqual(wire.call_threads, [('shutdown', threading.current_thread()),
                                                     ('close', threading.current_thread())])
            finally:
                resume.set()
                pending._thread.join(2)
            self.assertFalse(pending._thread.is_alive())
            self.assertTrue(pending._done.is_set())
            self.assertTrue(pending.abort().fallback_close)
            self.assertTrue(pending.abort().verified)
            self.assertEqual(wire.calls[-2:], [('shutdown', socket.SHUT_RD), ('close',)])

    def test_request_thread_abort_never_waits_on_its_own_done_event(self):
        wire = self.Wire(None)
        with patch('service.adapters.nanoleaf.socket.socket', return_value=wire):
            pending = self.begin(SocketHTTPTransport())
            self.assertTrue(wire.receiving.wait(2))
            with patch.object(pending._done, 'wait', side_effect=AssertionError('self wait')) as wait:
                wire.release.set()
                pending._thread.join(2)
                self.assertFalse(pending._thread.is_alive())
                wait.assert_not_called()
            self.assertTrue(pending._done.is_set())
            self.assertTrue(pending.abort().verified)
            self.assertFalse(pending.abort().fallback_close)
            self.assertEqual(wire.calls[-2:], [('shutdown', socket.SHUT_RD), ('close',)])
            self.assertEqual(wire.call_threads, [('shutdown', pending._thread), ('close', pending._thread)])

    def test_evidence_does_not_verify_a_descriptor_that_close_left_open(self):
        wire = self.Wire(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{')
        with patch('service.adapters.nanoleaf.socket.socket', return_value=wire), \
                patch.object(wire, 'close') as close:
            pending = self.begin(SocketHTTPTransport())
            with self.assertRaises(TransportFailure):
                pending.wait(2)
            evidence = pending.abort()
            self.assertTrue(pending._done.is_set())
            self.assertEqual(close.call_count, 1)
            self.assertEqual(wire.fileno(), 42)
            self.assertFalse(evidence.descriptor_closed)
            self.assertFalse(evidence.verified)
            self.assertFalse(evidence.fallback_close)

    def test_shutdown_error_still_closes_unconnected_socket(self):
        wire = self.Wire()
        with patch('service.adapters.nanoleaf.socket.socket', return_value=wire):
            with patch.object(wire, 'connect', side_effect=OSError(errno.ECONNREFUSED, 'synthetic-only')):
                with patch.object(wire, 'shutdown', side_effect=OSError(errno.ENOTCONN, 'synthetic-only')) as shutdown:
                    pending = self.begin(SocketHTTPTransport())
                    with self.assertRaises(TransportFailure) as failure:
                        pending.wait(2)
                    self.assertFalse(failure.exception.may_have_sent)
                    self.assertTrue(pending.abort().verified)
                    self.assertEqual(wire.fileno(), -1)
                    shutdown.assert_called_once_with(socket.SHUT_RD)
                    self.assertEqual([row[0] for row in wire.calls].count('close'), 1)

    def test_redirect_is_returned_without_following_or_retrying(self):
        wire = self.Wire(b'HTTP/1.1 302 Found\r\nLocation: http://192.0.2.1/\r\nContent-Length: 0\r\n\r\n')
        with patch('service.adapters.nanoleaf.socket.socket', return_value=wire) as factory:
            self.assertEqual(self.begin(SocketHTTPTransport()).wait(2).status, 302)
            self.assertEqual(factory.call_count, 1)
            self.assertEqual([r[0] for r in wire.calls].count('send'), 1)

    def test_truncated_oversize_and_ambiguous_framing_fail_closed_without_retry(self):
        for response in (
            b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{',
            b'HTTP/1.1 200 OK\r\nContent-Length: 999999999\r\n\r\n',
            b'HTTP/1.1 204 No Content\r\nContent-Length: 0\r\nContent-Length: 0\r\n\r\n',
            b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n',
            b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nContent-Length: 0\r\n\r\n',
            b'HTTP/1.1 204 No Content\r\nContent-Length: 1\r\n\r\nx',
        ):
            wire = self.Wire(response)
            with patch('service.adapters.nanoleaf.socket.socket', return_value=wire) as factory:
                pending = self.begin(SocketHTTPTransport())
                with self.assertRaises(TransportFailure):
                    pending.wait(2)
                self.assertTrue(pending.abort().verified)
                self.assertEqual(factory.call_count, 1)

    def test_closed_fence_prevents_send_even_after_connect(self):
        wire = self.Wire()
        with patch('service.adapters.nanoleaf.socket.socket', return_value=wire):
            pending = SocketHTTPTransport().begin_request('PUT', '/state', credential=b'synthetic-only',
                body={'on': {'value': False}}, timeout=33, is_current=lambda: False)
            with self.assertRaises(AdapterError):
                pending.wait(2)
            self.assertNotIn('send', [row[0] for row in wire.calls])
            self.assertTrue(pending.abort().verified)


class RealAbortiveSocketTests(unittest.TestCase):
    def open_exchange(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        try:
            listener.bind(('127.0.0.1', 0))
        except OSError as error:
            if (error.errno in (errno.EPERM, errno.EACCES) and os.environ.get('CI') != 'true'
                    and os.environ.get('LIGHTS_FAKE_REQUIRE_LOOPBACK') != '1'):
                self.skipTest('sandbox denies loopback bind; real Nanoleaf abort check not run')
            raise
        listener.listen(1)
        listener.settimeout(2)
        transport = SocketHTTPTransport('127.0.0.1', listener.getsockname()[1])
        pending = transport.begin_request('PUT', '/state', credential=b'synthetic-only',
                                          body={'on': {'value': False}}, timeout=33,
                                          is_current=lambda: True)
        peer, _ = listener.accept()
        self.addCleanup(peer.close)
        peer.settimeout(2)
        raw = b''
        while b'\r\n\r\n' not in raw:
            raw += peer.recv(4096)
        headers, body = raw.split(b'\r\n\r\n', 1)
        length = int(next(row.split(b':', 1)[1] for row in headers.split(b'\r\n')
                          if row.startswith(b'Content-Length:')))
        while len(body) < length:
            body += peer.recv(4096)
        return pending, peer

    def test_zero_linger_and_abortive_close_on_real_loopback_socket(self):
        pending, peer = self.open_exchange()
        self.assertEqual(struct.unpack('ii', pending._socket.getsockopt(socket.SOL_SOCKET, socket.SO_LINGER, 8)), (1, 0))
        self.assertIsNone(pending.wait(0))
        self.assertTrue(pending.abort().verified)
        self.assertEqual(pending._socket.fileno(), -1)
        # The peer remains open and sends no reply: abort must wake our reader
        # itself, without relying on peer closure or the 33-second timeout.
        self.assertTrue(pending._done.wait(2))
        # Shutdown must retain the final abortive close, rather than leave a
        # graceful FIN-only connection behind.
        with self.assertRaises(ConnectionResetError):
            peer.recv(1)

    def test_complete_valid_reply_closes_with_clean_eof_on_real_loopback_socket(self):
        pending, peer = self.open_exchange()
        self.assertEqual(struct.unpack('ii', pending._socket.getsockopt(socket.SOL_SOCKET, socket.SO_LINGER, 8)), (1, 0))
        peer.sendall(b'HTTP/1.1 204 No Content\r\nContent-Length: 0\r\n\r\n')
        self.assertEqual(pending.wait(2).status, 204)
        self.assertEqual(pending._socket.fileno(), -1)
        self.assertFalse(pending.abort().linger_zero)
        self.assertEqual(peer.recv(1), b'')

    def test_uncertain_reply_still_resets_real_loopback_socket(self):
        pending, peer = self.open_exchange()
        peer.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n')
        self.assertEqual(pending.wait(2).status, 200)
        self.assertTrue(pending.abort().verified)
        with self.assertRaises(ConnectionResetError):
            peer.recv(1)
