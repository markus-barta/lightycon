"""Interface-v2 boundary and storage-only recovery; synthetic transports only."""

from copy import deepcopy
from dataclasses import replace
import socket
import struct
import unittest
from unittest.mock import patch

from service.adapters.base import Adapter, AdapterError, DispatchContext, DispatchResult, PlaySettings, revision
from service.adapters.nanoleaf import HTTPReply, SocketHTTPTransport
from test_adapter_nanoleaf import ErrorAssertions, _call, adapter_fixture, frame, warm
import test_adapter_nanoleaf_recovery as recovery


class InterfaceV2Tests(ErrorAssertions, unittest.TestCase):
    def test_missing_and_expired_receipts_refuse_all_io_without_observations(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        self.assertIsInstance(adapter, Adapter)
        actions = (lambda **kw: adapter.apply_colours(frame(adapter), **kw),
                   lambda **kw: adapter.play_effect(adapter.read_effects().items[0].id, PlaySettings(), **kw),
                   lambda **kw: adapter.set_power(False, **kw),
                   lambda **kw: adapter.pairing_start(**kw),
                   lambda **kw: adapter.refresh('health', **kw),
                   lambda **kw: adapter.reconcile(epoch=1, **kw),
                   lambda **kw: adapter.publish_frame({}, **kw))
        before = adapter.snapshot(), list(fake.requests), deepcopy(adapter._attempted)
        for action in actions:
            for context in (None, DispatchContext(clock().mono, lambda: True),
                            DispatchContext(clock().mono + 3, lambda: 'unverified')):
                self.assertRefused('deadline-exceeded', lambda: action(context=context))
        self.assertEqual((adapter.snapshot(), fake.requests, adapter._attempted), before)

    def test_controller_fence_is_checked_between_components_and_at_completion(self):
        for complete in (False, True):
            adapter, fake, clock = adapter_fixture()
            warm(adapter)
            current = [True]
            fake.after = lambda *_: current.__setitem__(0, False)
            settings = PlaySettings(brightness=100 if complete else 80)
            result = adapter.apply_colours(frame(adapter, settings=settings),
                                           context=DispatchContext(clock().mono + 3, lambda: current[0]))
            self.assertEqual((result.outcome, result.error, result.cancelled),
                             ('accepted' if complete else 'known-partial', 'deadline-exceeded', True))
            self.assertEqual(result.components, ('accepted',) if complete else ('accepted', 'not-sent'))
            self.assertEqual(len(fake.commands), 1)
            self.assertIsNone(result.frame)
            self.assertIsNone(adapter.read_frame()['frame'])
            self.assertIsNone(adapter.snapshot().quarantine)

    def test_context_time_in_authority_load_never_restarts_refresh_deadline(self):
        adapter, fake, clock = adapter_fixture(load=False)
        adapter._load = lambda: (clock.advance(3), fake.load())[1]
        context = DispatchContext(clock().mono + 3, lambda: True)
        result = adapter.refresh('health', context=context)
        self.assertEqual((result.outcome, result.error), ('not-sent', 'deadline-exceeded'))
        self.assertEqual(fake.requests, [])
        self.assertEqual(adapter._attempted, {})
        self.assertIsNone(adapter.observe().checked_at)

    def test_frame_remap_preserves_receipt_shape_samples_and_requires_live_receipt(self):
        adapter, fake, _ = adapter_fixture()
        warm(adapter)
        result = _call(adapter, 'apply_colours', frame(adapter))
        self.assertIsInstance(result, DispatchResult)
        original = deepcopy(result.frame)
        candidate = deepcopy(original)
        candidate['sent']['program'] = 'reference-scene'
        candidate['sent'].pop('frame')
        candidate['sent']['frame'] = revision(candidate)
        before = list(fake.requests)
        remapped = _call(adapter, 'publish_frame', candidate)
        self.assertEqual((remapped.outcome, remapped.error, remapped.frame), ('accepted', None, candidate))
        remapped.frame['samples'].clear()
        self.assertEqual(adapter.read_frame()['frame'], candidate)
        tampered = deepcopy(candidate)
        tampered['samples'][0]['colour'] = {'ct': 370}
        self.assertRefused('bad-request', lambda: _call(adapter, 'publish_frame', tampered))
        self.assertEqual(adapter.read_frame()['frame'], candidate)
        self.assertEqual(adapter.clear_frame().outcome, 'accepted')
        self.assertRefused('bad-request', lambda: _call(adapter, 'publish_frame', candidate))
        self.assertEqual(fake.requests, before)

    def test_scene_remap_cannot_overwrite_a_different_receipt_at_completion(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        original = _call(adapter, 'apply_colours', frame(adapter)).frame
        candidate = deepcopy(original)
        candidate['sent']['program'] = 'reference-scene'
        candidate['sent'].pop('frame')
        candidate['sent']['frame'] = revision(candidate)
        replacement = deepcopy(original)
        replacement['sent']['at'] += 1
        replacement['sent'].pop('frame')
        replacement['sent']['frame'] = revision(replacement)
        accept = adapter._accept
        calls = []
        def changed(current, deadline):
            accept(current, deadline)
            calls.append(None)
            if len(calls) == 2:
                adapter._frame = deepcopy(replacement)
        adapter._accept = changed
        result = adapter.publish_frame(candidate, context=DispatchContext(clock().mono + 3, lambda: True))
        self.assertEqual((result.outcome, result.error), ('not-sent', 'deadline-exceeded'))
        self.assertEqual(adapter.read_frame()['frame'], replacement)

    def test_direct_connection_precheck_is_pure_and_noop_retains_all_caches(self):
        adapter, fake, _ = adapter_fixture()
        warm(adapter)
        _call(adapter, 'apply_colours', frame(adapter))
        before = adapter.snapshot(), adapter.read_frame(), adapter.read_layout(), adapter.read_effects(), list(fake.requests)
        for mode, fallback, word in (('direct', True, 'ha-unbound'), ('home-assistant', False, 'ha-unbound'),
                                     ('invalid', False, 'bad-request'), ('direct', 1, 'bad-request')):
            self.assertEqual(adapter.connection_refusal(mode=mode, fallback=fallback), word)
            self.assertRefused(word, lambda: adapter.configure_connection(mode=mode, fallback=fallback))
        self.assertIsNone(adapter.connection_refusal(mode='direct', fallback=False))
        self.assertEqual(adapter.configure_connection(mode='direct', fallback=False).outcome, 'accepted')
        self.assertEqual((adapter.snapshot(), adapter.read_frame(), adapter.read_layout(),
                          adapter.read_effects(), fake.requests), before)

    def test_stop_with_no_context_fences_locally_and_listed_only_changes_nothing(self):
        adapter, fake, _ = adapter_fixture()
        warm(adapter)
        _call(adapter, 'apply_colours', frame(adapter))
        before = adapter.snapshot().generation, list(fake.requests)
        result = adapter.set_power(False, stop=True)
        self.assertEqual((result.outcome, result.error, result.cancelled), ('not-sent', 'deadline-exceeded', True))
        self.assertGreater(adapter.snapshot().generation, before[0])
        self.assertIsNone(adapter.read_frame()['frame'])
        self.assertEqual(fake.requests, before[1])
        adapter.config = replace(adapter.config, listed_only=True)
        before = adapter.snapshot()
        result = adapter.set_power(False, stop=True)
        self.assertEqual((result.outcome, result.error, result.cancelled), ('not-sent', 'listed-only', False))
        self.assertEqual(adapter.snapshot(), before)

    def test_epoch_reconciliation_snapshot_is_detached_and_has_real_ordering_evidence(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        fake.fault = 'timeout-after-write'
        uncertain = _call(adapter, 'set_power', False)
        quarantine = adapter.snapshot().quarantine
        self.assertEqual(uncertain.quarantine_epoch, quarantine.epoch)
        self.assertEqual(quarantine.dispatches, (1,))
        fake.fault = None
        before = list(fake.requests), list(fake.barriers)
        self.assertRefused('ambiguous-command', lambda: _call(adapter, 'reconcile', epoch=quarantine.epoch + 1))
        self.assertEqual((fake.requests, fake.barriers), before)
        self.assertEqual(_call(adapter, 'refresh', 'health').outcome, 'accepted')
        self.assertEqual(adapter.snapshot().quarantine, quarantine)
        result = _call(adapter, 'reconcile', epoch=quarantine.epoch)
        snapshot = adapter.snapshot()
        self.assertEqual((result.outcome, result.error, result.quarantine_epoch), ('accepted', None, None))
        self.assertTrue(snapshot.reconciliation.qualifies(quarantine))
        self.assertFalse(snapshot.reconciliation.cleared_by_relaxation)
        snapshot.reconciliation.state.clear()
        self.assertTrue(adapter.snapshot().reconciliation.state)
        self.assertIsNone(adapter.read_frame()['frame'])

    def test_nearest_even_frame_time_uses_shared_public_projection(self):
        adapter, _, clock = adapter_fixture()
        warm(adapter)
        clock.wall = 1000.12345
        receipt = _call(adapter, 'apply_colours', frame(adapter)).frame
        self.assertEqual(receipt['sent']['at'], 1000.1234)
        canonical = deepcopy(receipt)
        digest = canonical['sent'].pop('frame')
        self.assertEqual(digest, revision(canonical))


class PersistenceLowTests(ErrorAssertions, unittest.TestCase):
    pending = recovery.RecoveryTests.pending
    clear_by_relaxation = recovery.RecoveryTests.clear_by_relaxation

    def test_transient_idle_save_failure_clears_after_success_without_recovery_proof(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        fake.reconciliation_barrier = None
        _call(adapter, 'set_power', False)
        save = fake.recovery_store.save
        fake.recovery_store.save = lambda _: False
        clock.advance(3)
        adapter.tick()  # must not raise into the scheduler
        self.assertTrue(adapter.observe().ambiguous)
        self.assertTrue(fake.recovery_store.value['work'])
        fake.recovery_store.save = save
        adapter.tick()
        self.assertIsNone(adapter.snapshot().quarantine)
        self.assertEqual(fake.recovery_store.value['work'], [])
        self.assertIsNone(fake.recovery_store.value['epoch'])
        self.assertIsNone(adapter._monitor)
        self.assertIsNone(adapter.read_frame()['frame'])
        self.assertEqual(_call(adapter, 'set_power', False).outcome, 'accepted')

    def test_failed_presend_save_retires_known_unsent_marker_then_recovers_locally(self):
        adapter, fake, _ = adapter_fixture()
        warm(adapter)
        fake.reconciliation_barrier = None
        save = fake.recovery_store.save
        fake.recovery_store.save = lambda _: False
        result = _call(adapter, 'set_power', False)
        self.assertEqual((result.outcome, result.error), ('not-sent', 'ambiguous-command'))
        self.assertEqual(result.components, ('not-sent',))
        self.assertEqual(fake.commands, [])
        self.assertEqual(adapter._work, {})
        self.assertIsNotNone(adapter.snapshot().quarantine)
        fake.recovery_store.save = save
        adapter.tick()
        self.assertIsNone(adapter.snapshot().quarantine)
        self.assertEqual(fake.recovery_store.value['work'], [])

    def test_k_reset_save_failure_is_scheduler_safe_and_retried(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        adapter._suspicions, adapter._last_suspicion_mono = 1, clock().mono - 86400
        save = fake.recovery_store.save
        fake.recovery_store.save = lambda _: False
        adapter.tick()
        self.assertTrue(adapter.observe().ambiguous)
        fake.recovery_store.save = save
        adapter.tick()
        self.assertIsNone(adapter.snapshot().quarantine)
        self.assertEqual(fake.recovery_store.value['suspicions'], 0)

    def test_successful_save_cannot_clear_real_uncertainty_or_failed_clearance(self):
        adapter, fake, clock, _, _, _ = self.pending()
        clock.advance(30)
        adapter.tick()
        clock.advance(5)
        save = fake.recovery_store.save
        fake.recovery_store.save = lambda _: False
        self.assertRefused('ambiguous-command', lambda: _call(adapter, 'reconcile'))
        epoch = adapter.snapshot().quarantine.epoch
        fake.recovery_store.save = save
        adapter._persist()
        self.assertEqual(adapter.snapshot().quarantine.epoch, epoch)
        self.assertTrue(adapter._work)
        self.assertEqual(_call(adapter, 'reconcile').outcome, 'accepted')
        evidence = adapter.snapshot().reconciliation
        self.assertTrue(evidence.cleared_by_relaxation)
        self.assertFalse(evidence.ordered)

    def test_late_reply_reclassifies_dispatch_without_clearing_epoch(self):
        adapter, _, _, pending, _, _ = self.pending()
        before = adapter.snapshot()
        self.assertTrue(before.dispatches[0].draining)
        pending.reply = HTTPReply(204, controller_response=True)
        adapter.tick()
        after = adapter.snapshot()
        self.assertEqual(after.quarantine, before.quarantine)
        self.assertEqual((after.dispatches[0].outcome, after.dispatches[0].draining,
                          after.dispatches[0].late_reply), ('accepted', False, True))
        self.assertIsNone(adapter.read_frame()['frame'])


class InvalidJsonCloseModeTests(unittest.TestCase):
    def test_complete_get_with_invalid_json_retains_abortive_close(self):
        wire = recovery.SocketTransportTests.Wire(b'HTTP/1.1 200 OK\r\nContent-Length: 1\r\n\r\n{')
        with patch('service.adapters.nanoleaf.socket.socket', return_value=wire):
            pending = SocketHTTPTransport().begin_request('GET', '/state', credential=b'synthetic-only',
                body=None, timeout=3, is_current=lambda: True)
            with self.assertRaises(AdapterError) as failed:
                pending.wait(2)
            self.assertEqual(failed.exception.word, 'bad-request')
            self.assertTrue(pending.abort().verified)
            self.assertEqual([row for row in wire.calls if row[0] == 'linger'],
                             [('linger', socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))])
            self.assertEqual(wire.fileno(), -1)


if __name__ == '__main__':
    unittest.main()
