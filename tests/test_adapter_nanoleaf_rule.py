"""Binding-rule regressions. Synthetic transports only; no firmware acceptance."""

from dataclasses import replace
import threading
import unittest
from unittest.mock import patch

from service.adapters.base import AdapterError, ColourFrame, PlaySettings, Sample, canonical_bytes
from service.adapters.nanoleaf import HTTPReply, NanoleafAdapter, VENDOR_SIDE_LENGTHS, panel_layout
from test_adapter_nanoleaf import adapter_fixture, frame, warm
from test_adapter_nanoleaf import ErrorAssertions, _call


class GeometryAmendmentTests(ErrorAssertions, unittest.TestCase):
    def test_device_nominal_and_placeholder_are_required_and_hash_published_values(self):
        adapter, fake, clock = adapter_fixture()
        rows = fake.layout['layout']['positionData']
        rows[1]['shapeType'] = 65535
        warm(adapter)
        layout = adapter.read_layout()
        self.assertEqual([(p['side_length'], p['side_source']) for p in layout.geometry['panels']],
                         [(100, 'nominal'), (1, 'placeholder')])
        self.assertEqual(set(layout.geometry['panels'][0]),
                         {'id', 'x', 'y', 'orientation', 'side_length', 'side_source', 'shape', 'renderable'})
        nominal = layout.revision
        with patch.dict(VENDOR_SIDE_LENGTHS, {2: 101}):  # unused shape: no hash change
            _call(adapter, 'refresh', 'layout')
            self.assertEqual(adapter.read_layout().revision, nominal)
        with patch.dict(VENDOR_SIDE_LENGTHS, {3: 101}):
            _call(adapter, 'refresh', 'layout')
            self.assertNotEqual(adapter.read_layout().revision, nominal)
        fake.layout['layout']['sideLength'] = 20
        _call(adapter, 'refresh', 'layout')
        self.assertEqual([(p['side_length'], p['side_source']) for p in adapter.read_layout().geometry['panels']],
                         [(20, 'device'), (20, 'device')])
        self.assertLessEqual(len(canonical_bytes(adapter.read_layout().envelope('panels'))), 131072)

    def test_nominal_table_covers_each_documented_scalar_shape(self):
        expected = {0: 150, 2: 100, 3: 100, 4: 100, 7: 67, 8: 134, 9: 67,
                    14: 134, 15: 33.5, 16: 11, 17: 154, 18: 77, 19: 11, 20: 11,
                    29: 50, 30: 180, 31: 180, 32: 180}
        adapter, fake, _ = adapter_fixture()
        raw = fake.layout['layout']
        raw.update(numPanels=len(expected), positionData=[
            dict(panelId=i, x=i * 200, y=0, o=0, shapeType=shape)
            for i, shape in enumerate(expected)])
        geometry, _, safe = panel_layout(raw, {'value': 0})
        self.assertEqual([(p['side_length'], p['side_source']) for p in geometry['panels']],
                         [(value, 'nominal') for value in expected.values()])
        self.assertFalse(safe)
        self.assertFalse(geometry['panels'][8]['renderable'])  # type15 remains unknown

    def test_rotation_requires_private_confirmation_and_keeps_effects_and_power(self):
        adapter, fake, clock = adapter_fixture(irregular=True)
        warm(adapter)
        detail = adapter.read_layout()
        self.assertEqual((detail.status, detail.reason, detail.observed_at, detail.revision,
                          detail.geometry, detail.path),
                         ('unavailable', 'orientation-unconfirmed', None, None, None, None))
        self.assertFalse(adapter.capabilities().spatial)
        invalid = ColourFrame(0, PlaySettings(), (Sample('panel:11', {'ct': 370}),), '0' * 64)
        self.assertRefused('unsupported', lambda: _call(adapter, 'apply_colours', invalid))
        _call(adapter, 'set_power', False)
        _call(adapter, 'play_effect', adapter.read_effects().items[0].id, PlaySettings())
        self.assertEqual([c.operation for c in fake.commands], ['off', 'colour', 'effect'])
        adapter._orientation_confirmed = True  # private configuration only
        self.assertEqual(adapter.read_layout().status, 'ready')
        self.assertTrue(adapter.capabilities().spatial)
        clock.advance(901)
        adapter._orientation_confirmed = False
        self.assertEqual(adapter.read_layout().reason, 'orientation-unconfirmed')
        fake.layout['globalOrientation']['value'] = 360
        _call(adapter, 'refresh', 'health')
        _call(adapter, 'refresh', 'layout')
        self.assertEqual(adapter.read_layout().status, 'ready')

    def test_rotation_precedence_preserves_unavailable_and_unsupported_rows(self):
        adapter, fake, _ = adapter_fixture(irregular=True)
        warm(adapter)
        for obs, expected in ((replace(adapter.observe(), direct_paired=False), ('unavailable', 'not-paired')),
                              (replace(adapter.observe(), supported=False), ('unsupported', 'not-supported')),
                              (replace(adapter.observe(), selected='home-assistant'), ('unsupported', 'home-assistant'))):
            original = adapter._obs
            adapter._obs = obs
            self.assertEqual((adapter.read_layout().status, adapter.read_layout().reason), expected)
            adapter._obs = original
        fake.layout['layout']['sideLength'] = -1
        _call(adapter, 'refresh', 'layout')
        self.assertEqual(adapter.read_layout().reason, 'invalid-layout')


class WriteClassificationTests(ErrorAssertions, unittest.TestCase):
    def test_only_complete_controller_bodyless_204_accepts_and_warnings_are_bounded(self):
        codes = []
        adapter, fake, _ = adapter_fixture(warning_sink=codes.append)
        warm(adapter)
        request = fake.request
        def warning(*args, **kwargs):
            return replace(request(*args, **kwargs), warnings=('synthetic-private-warning' * 100,) * 20)
        fake.request = warning
        _call(adapter, 'apply_colours', frame(adapter, settings=PlaySettings(brightness=100)))
        self.assertEqual(adapter.dispatch_status().outcome, 'accepted')
        self.assertEqual(codes, ['nanoleaf-warning-unknown'] * 8)
        self.assertNotIn('synthetic-private-warning', repr(adapter.dispatch_status()))
        self.assertEqual(adapter.read_frame()['frame']['sent']['confirmation'], 'response')

    def test_status_junk_truncation_and_intermediary_do_not_establish_outcome(self):
        for response in (HTTPReply(204), HTTPReply(200, b'{}', controller_response=True),
                         HTTPReply(204, b'{', controller_response=True),
                         HTTPReply(503, b'', controller_response=True),
                         HTTPReply(429, b'', controller_response=True),
                         HTTPReply(400, b'upstream'), HTTPReply(422, b'', controller_response=False)):
            with self.subTest(response=response):
                adapter, fake, _ = adapter_fixture()
                warm(adapter)
                original = fake.request
                def request(*args, **kwargs):
                    original(*args, **kwargs)
                    return response
                fake.request = request
                self.assertRefused('ambiguous-command', lambda: _call(adapter, 'set_power', False))
                self.assertTrue(adapter.observe().ambiguous)
                self.assertEqual(adapter.dispatch_status().outcome, 'uncertain')
                self.assertTrue(adapter.dispatch_status().cancelled)
                self.assertIsNone(adapter.read_frame()['frame'])

    def test_all_five_classes_and_error_attachment_cover_batches_and_local_refusals(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        fake.fault = 'timeout-before-write'
        self.assertRefused('device-unreachable', lambda: _call(adapter, 'apply_colours', frame(adapter)))
        self.assertEqual(adapter.dispatch_status().outcome, 'not-sent')
        self.assertFalse(adapter.observe().ambiguous)
        fake.fault, fake.reply_status = None, 400
        self.assertRefused('bad-request', lambda: _call(adapter, 'apply_colours', frame(adapter)))
        self.assertEqual(adapter.dispatch_status().outcome, 'definitely-rejected')
        fake.reply_status = None
        fake.after = lambda *_: setattr(fake, 'reply_status', 400)
        result = _call(adapter, 'apply_colours', frame(adapter))
        self.assertEqual((result.outcome, result.error), ('known-partial', 'bad-request'))
        self.assertEqual(result.components, ('accepted', 'definitely-rejected'))
        self.assertFalse(adapter.observe().ambiguous)
        self.assertIsNone(adapter.read_frame()['frame'])
        fake.reply_status = None
        _call(adapter, 'apply_colours', frame(adapter))
        self.assertEqual(adapter.dispatch_status().outcome, 'accepted')
        calls = list(fake.requests)
        adapter._lane._lock.acquire()
        try:
            self.assertRefused('deadline-exceeded', lambda: _call(adapter, 'apply_colours', frame(adapter)))
        finally:
            adapter._lane._lock.release()
        self.assertEqual(adapter.dispatch_status().outcome, 'not-sent')
        self.assertEqual(fake.requests, calls)

    def test_accepted_component_and_not_sent_component_are_partial_without_quarantine(self):
        adapter, fake, _ = adapter_fixture()
        warm(adapter)
        fake.after = lambda *_: setattr(fake, 'fault', 'timeout-before-write')
        self.assertRefused('device-unreachable', lambda: _call(adapter, 'apply_colours', frame(adapter)))
        self.assertEqual(adapter.dispatch_status().outcome, 'known-partial')
        self.assertEqual(adapter.dispatch_status().components, ('accepted', 'not-sent'))
        self.assertFalse(adapter.observe().ambiguous)
        self.assertIsNone(adapter.read_frame()['frame'])

    def test_late_accepted_component_keeps_accounting_but_never_publishes(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        good = frame(adapter, settings=PlaySettings(brightness=100))
        fake.after = lambda *_: clock.advance(3)
        self.assertRefused('deadline-exceeded', lambda: _call(adapter, 'apply_colours', good))
        report = adapter.dispatch_status()
        self.assertEqual(report.outcome, 'accepted')
        self.assertTrue(report.cancelled)
        self.assertFalse(adapter.observe().ambiguous)
        self.assertIsNone(adapter.read_frame()['frame'])

    def test_cancellation_and_deadline_at_response_completion_fence_acceptance(self):
        for change in ('cancel', 'route', 'deadline'):
            adapter, fake, clock = adapter_fixture()
            warm(adapter)
            original = adapter._dispatch
            def dispatch(*args, **kwargs):
                result = original(*args, **kwargs)
                if change == 'cancel':
                    adapter.invalidate()
                elif change == 'route':
                    adapter._obs = replace(adapter._obs, selected='home-assistant')
                else:
                    clock.advance(3)
                return result
            adapter._dispatch = dispatch
            good = frame(adapter, settings=PlaySettings(brightness=100))
            self.assertRefused('deadline-exceeded', lambda: _call(adapter, 'apply_colours', good))
            self.assertEqual(adapter.dispatch_status().outcome, 'accepted')
            self.assertTrue(adapter.dispatch_status().cancelled)
            self.assertIsNone(adapter.read_frame()['frame'])
            self.assertFalse(adapter.observe().ambiguous)

    def test_uncertainty_is_quarantined_before_the_transport_permit_is_released(self):
        adapter, fake, _ = adapter_fixture()
        warm(adapter)
        seen = []
        original = adapter._quarantine
        def quarantine(operation):
            seen.append(adapter._lane._lock.locked())
            original(operation)
        adapter._quarantine = quarantine
        fake.fault = 'timeout-after-write'
        self.assertRefused('ambiguous-command', lambda: _call(adapter, 'set_power', False))
        self.assertEqual(seen, [True])

    def test_uncertain_write_preserves_truth_precedence_and_quarantine(self):
        for known, external, word in ((True, True, 'syncing'), (False, False, 'sync-unknown'),
                                      (False, True, 'syncing'), (True, False, 'ambiguous-command')):
            with self.subTest(known=known, external=external):
                adapter, fake, _ = adapter_fixture()
                warm(adapter)
                fake.after = lambda *_: setattr(adapter, '_obs', replace(
                    adapter._obs, external_sync=external, guard_known=known))
                fake.fault = 'timeout-after-write'
                result = _call(adapter, 'set_power', False)
                snapshot = adapter.snapshot()
                self.assertEqual(adapter.truth().connection['blocked'], word)
                self.assertEqual((result.outcome, result.error, result.cancelled, result.components, result.frame),
                                 ('uncertain', word, True, ('uncertain',), None))
                self.assertGreater(result.quarantine_epoch, 0)
                self.assertEqual(result.quarantine_epoch, snapshot.quarantine.epoch)
                self.assertTrue(snapshot.observation.ambiguous)
                self.assertEqual(tuple(r.outcome for r in snapshot.dispatches), ('uncertain',))
                self.assertEqual(adapter.dispatch_status(), result)
                self.assertIsNone(adapter.read_frame()['frame'])
                self.assertEqual(len(fake.commands), 1)
                before = list(fake.requests)
                self.assertEqual(_call(adapter, 'set_power', False).error, word)
                self.assertEqual(fake.requests, before)
                self.assertEqual(adapter.snapshot().quarantine, snapshot.quarantine)

    def test_invalid_public_numbers_refuse_without_overflow_or_dispatch(self):
        adapter, fake, _ = adapter_fixture()
        warm(adapter)
        good = frame(adapter)
        for value in (10**1000, -10**1000, True, float('nan'), float('inf'), '1'):
            invalid = replace(good, samples=tuple(Sample(s.point, {'hue': value, 'sat': 100}) for s in good.samples))
            self.assertRefused('bad-request', lambda: _call(adapter, 'apply_colours', invalid))
            self.assertEqual(adapter.dispatch_status().outcome, 'not-sent')
        self.assertEqual(fake.commands, [])

    def test_default_colour_cannot_be_silently_discarded(self):
        adapter, fake, _ = adapter_fixture()
        warm(adapter)
        _call(adapter, 'apply_colours', frame(adapter))
        before = list(fake.commands)
        _call(adapter, 'set_power', True, colour={'ct': 370})
        self.assertEqual(len(fake.commands), len(before) + 2)
        self.assertEqual(fake.commands[-2].points, ('panel:11', 'panel:12'))
        self.assertEqual(fake.commands[-2].fields[0][1:], fake.commands[-2].fields[1][1:])
        self.assertIsNone(adapter.read_frame()['frame'])
        self.assertTrue(adapter.dispatch_status().cancelled)


class QuarantineEpochTests(ErrorAssertions, unittest.TestCase):
    def uncertain(self, *, bulk=False, **options):
        adapter, fake, clock = adapter_fixture(**options)
        warm(adapter)
        good = frame(adapter)
        fake.fault = 'timeout-after-write'
        self.assertRefused('ambiguous-command', lambda: _call(adapter, 'apply_colours', good) if bulk else _call(adapter, 'set_power', False))
        fake.fault = None
        return adapter, fake, clock, good

    def test_first_complete_ordered_observation_records_different_result_and_stays_stopped(self):
        cancellations = []
        adapter, fake, clock, _ = self.uncertain(cancel_pending=lambda *args: cancellations.append(args))
        self.assertTrue(cancellations)
        self.assertIsNotNone(cancellations[-1][1])
        epoch = adapter._epoch.number
        fake.settled = False
        _call(adapter, 'refresh', 'health')
        self.assertTrue(adapter.observe().ambiguous)
        fake.settled = True
        fake.state.update(on={'value': True}, brightness={'value': 23}, colorMode='ct', ct={'value': 4000})
        fake.current = 'Second'
        writes = list(fake.commands)
        _call(adapter, 'reconcile')
        self.assertFalse(adapter.observe().ambiguous)
        self.assertIsNone(adapter._epoch)
        self.assertEqual(adapter._reconciled['state'], (True, 23, 'ct', 4000))
        self.assertEqual(adapter._reconciled['current'].effect.name, 'Second')
        self.assertEqual(fake.commands, writes)
        self.assertIsNone(adapter.read_frame()['frame'])
        self.assertEqual(adapter.dispatch_status().quarantine_epoch, epoch)  # historical accounting retained

    def test_full_state_and_current_effect_are_both_required(self):
        for missing in ('on', 'brightness', 'colorMode', 'hue', 'sat', 'ct', 'effect'):
            with self.subTest(missing=missing):
                adapter, fake, _, _ = self.uncertain()
                if missing == 'ct':
                    fake.state['colorMode'] = 'ct'
                if missing == 'effect':
                    fake.current = None
                else:
                    fake.state.pop(missing)
                _call(adapter, 'refresh', 'health')
                self.assertTrue(adapter.observe().ambiguous)
                self.assertIsNotNone(adapter._epoch)

    def test_bulk_requires_firmware_specific_complete_observation_never_whole_state(self):
        adapter, fake, _, good = self.uncertain(bulk=True)
        for surface in ('layout', 'effect-list', 'current', 'health'):
            _call(adapter, 'refresh', surface)
            self.assertTrue(adapter.observe().ambiguous)
        adapter._bulk_reconciler = lambda *_a, **_k: good.samples[:1]
        _call(adapter, 'reconcile')
        self.assertTrue(adapter.observe().ambiguous)
        actual = tuple(Sample(s.point, {'hue': 120, 'sat': 50}) for s in good.samples)
        adapter._bulk_reconciler = lambda *_a, **_k: actual
        writes = list(fake.commands)
        _call(adapter, 'reconcile')
        self.assertFalse(adapter.observe().ambiguous)
        self.assertEqual(adapter._reconciled['samples'], actual)
        self.assertEqual(fake.commands, writes)
        self.assertIsNone(adapter.read_frame()['frame'])

    def test_uncertain_dispatch_keeps_epoch_when_reconciled_before_reporting(self):
        adapter, fake, _ = adapter_fixture()
        warm(adapter)
        original = adapter._report
        epochs = []
        def report(operation, **kwargs):
            if adapter._epoch is not None and not epochs:
                epochs.append(adapter._epoch.number)
                fake.fault = None
                _call(adapter, 'reconcile')
            return original(operation, **kwargs)
        adapter._report = report
        fake.fault = 'timeout-after-write'
        result = _call(adapter, 'set_power', False)
        self.assertEqual((result.outcome, result.error, result.quarantine_epoch),
                         ('uncertain', 'ambiguous-command', epochs[0]))
        self.assertFalse(adapter.observe().ambiguous)
        self.assertEqual(adapter.dispatch_status().quarantine_epoch, epochs[0])
        self.assertIsNone(adapter.read_frame()['frame'])

    def test_old_epoch_cannot_clear_newer_uncertainty(self):
        adapter, fake, _, _ = self.uncertain()
        old = adapter._epoch.number
        def replace_epoch(method, resource):
            if resource == '/state':
                adapter._quarantine(dict(components=[], kinds={'power'}, cancelled=False))
        fake.after = replace_epoch
        _call(adapter, 'reconcile')
        self.assertGreater(adapter._epoch.number, old)
        self.assertTrue(adapter.observe().ambiguous)
        _call(adapter, 'reconcile')
        self.assertFalse(adapter.observe().ambiguous)

    def test_reconciliation_epoch_survives_playback_cancellation_but_not_binding_changes(self):
        adapter, fake, _, _ = self.uncertain()
        adapter.invalidate()
        _call(adapter, 'reconcile')
        self.assertFalse(adapter.observe().ambiguous)
        adapter, fake, _, _ = self.uncertain()
        original = adapter.config
        adapter.config = replace(original, credential_owner='other-synthetic-binding')
        _call(adapter, 'reconcile')
        self.assertTrue(adapter.observe().ambiguous)
        adapter.config = original
        adapter._transport.reconciliation_barrier = None
        _call(adapter, 'reconcile')
        self.assertTrue(adapter.observe().ambiguous)  # no proof never becomes success

    def test_stop_off_guards_cancel_locally_and_never_clear_by_acknowledgement(self):
        adapter, fake, clock, _ = self.uncertain()
        clock.advance(31)
        before = list(fake.commands)
        for obs, word in ((replace(adapter._obs, external_sync=True), 'syncing'),
                          (replace(adapter._obs, guard_known=False), 'sync-unknown'),
                          (adapter._obs, 'ambiguous-command')):
            adapter._obs = obs
            generation = adapter._generation
            self.assertRefused(word, lambda: _call(adapter, 'set_power', False))
            self.assertGreater(adapter._generation, generation)
            self.assertTrue(adapter.dispatch_status().cancelled)
            self.assertTrue(adapter.observe().ambiguous)
        self.assertEqual(fake.commands, before)
        adapter, fake, _ = adapter_fixture(listed=True)
        generation = adapter._generation
        self.assertRefused('listed-only', lambda: _call(adapter, 'set_power', False))
        self.assertEqual(adapter._generation, generation)
        self.assertFalse(adapter.dispatch_status().cancelled)

    def test_quarantine_does_not_spread_to_independent_controller_sharing_budget(self):
        adapter, fake, clock, _ = self.uncertain()
        other, second, _ = adapter_fixture(clock=clock, lane=adapter._lane)
        warm(other)
        _call(other, 'set_power', False)
        self.assertEqual(second.commands[-1].operation, 'off')
        self.assertTrue(adapter.observe().ambiguous)
        self.assertFalse(other.observe().ambiguous)

    def test_reconstructing_adapter_retains_epoch_until_qualifying_observation(self):
        adapter, fake, clock, _ = self.uncertain()
        epoch = adapter.quarantine_status()
        restarted = NanoleafAdapter(adapter.config, transport=fake, clock=clock,
                                    wait=clock.advance, load_credential=fake.load,
                                    reviewed_panels=(11, 12), restore_quarantine=epoch,
                                    recovery_store=fake.recovery_store)
        self.assertEqual(restarted.truth().connection['blocked'], 'ambiguous-command')
        fake.settled = False
        writes = list(fake.commands)
        restarted.tick()
        self.assertGreaterEqual(restarted.quarantine_status().number, epoch.number)
        fake.settled = True
        clock.advance(5)
        restarted.tick()
        self.assertFalse(restarted.observe().ambiguous)
        self.assertEqual(fake.commands, writes)
        self.assertIsNone(restarted.read_frame()['frame'])

    def test_restart_time_and_route_changes_never_reconcile(self):
        adapter, fake, clock, _ = self.uncertain()
        epoch = adapter._epoch
        adapter.invalidate()
        clock.advance(3600)
        adapter._obs = replace(adapter._obs, selected='home-assistant')
        _call(adapter, 'refresh', 'health')
        self.assertIs(adapter._epoch, epoch)
        self.assertTrue(adapter.observe().ambiguous)


class ObservationAndLockTests(ErrorAssertions, unittest.TestCase):
    def test_skipped_observation_preserves_failure_marker_and_cannot_extend_health(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        observation, layout = adapter.observe(), adapter.read_layout()
        adapter._lane._lock.acquire()
        try:
            for surface in ('health', 'layout', 'effect-list', 'current'):
                _call(adapter, 'refresh', surface)
            self.assertEqual(adapter.observe(), observation)
            self.assertEqual(adapter.read_layout(), layout)
            clock.advance(31)
            _call(adapter, 'refresh', 'health')
            self.assertEqual(adapter.observe(), observation)
            self.assertEqual(adapter.truth().state, 'offline')
        finally:
            adapter._lane._lock.release()
        self.assertFalse(adapter.observe().ambiguous)

    def test_actual_failures_stale_only_the_affected_surface(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        obs, effects = adapter.observe(), adapter.read_effects()
        fake.reply_status = 429
        _call(adapter, 'refresh', 'layout')
        self.assertEqual((adapter.read_layout().status, adapter.read_layout().reason), ('stale', 'device-unreachable'))
        self.assertEqual(adapter.observe(), obs)
        self.assertEqual(adapter.read_effects(), effects)
        self.assertFalse(adapter.observe().ambiguous)

    def test_definitive_unavailability_and_rejected_authority_cancel_immediately(self):
        for fault in ('offline', 'unauthorized'):
            adapter, fake, _ = adapter_fixture()
            warm(adapter)
            _call(adapter, 'apply_colours', frame(adapter))
            generation = adapter._generation
            fake.fault = fault
            _call(adapter, 'refresh', 'health')
            self.assertNotEqual(adapter.truth().state, 'ready')
            self.assertGreater(adapter._generation, generation)
            self.assertIsNone(adapter.read_frame()['frame'])
            self.assertFalse(adapter.observe().ambiguous)

    def test_network_and_rate_waits_leave_snapshot_lock_free(self):
        for timing in ('network', 'wait'):
            with self.subTest(timing=timing):
                adapter, fake, clock = adapter_fixture()
                warm(adapter)
                acquired = []
                def inspect(*_):
                    def reader():
                        ok = adapter._lock.acquire(timeout=2)
                        acquired.append(ok)
                        if ok:
                            try:
                                adapter.observe()
                                adapter.read_frame()
                            finally:
                                adapter._lock.release()
                    thread = threading.Thread(target=reader)
                    thread.start()
                    thread.join(3)
                    self.assertFalse(thread.is_alive())
                if timing == 'network':
                    fake.before = inspect
                else:
                    def wait(seconds):
                        inspect()
                        clock.advance(seconds)
                    adapter._lane.wait = wait
                _call(adapter, 'apply_colours', frame(adapter, settings=PlaySettings(brightness=100)))
                self.assertEqual(acquired, [True])

    def test_late_read_cannot_commit_across_route_or_ownership_change(self):
        for change in ('route', 'lease'):
            lease = [True]
            adapter, fake, _ = adapter_fixture(is_current=lambda: lease[0])
            warm(adapter)
            old = adapter.read_layout()
            fake.layout['layout']['positionData'][0]['x'] = 99
            def changed(*_):
                if change == 'route':
                    adapter._obs = replace(adapter._obs, selected='home-assistant')
                else:
                    lease[0] = False
            fake.after = changed
            _call(adapter, 'refresh', 'layout')
            self.assertEqual(adapter._layout.read(adapter.clock()), old)

    def test_snapshot_wait_counts_towards_complete_receipt_deadline(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        good = frame(adapter)
        before = list(fake.requests)
        entered, outcomes = threading.Event(), []
        fence = adapter._fence
        def started(*args):
            entered.set()
            return fence(*args)
        adapter._fence = started
        adapter._lock.acquire()
        def worker():
            result = _call(adapter, 'apply_colours', good, received_at=clock().mono)
            outcomes.append(result.error)
        thread = threading.Thread(target=worker)
        thread.start()
        try:
            self.assertTrue(entered.wait(5))
            clock.advance(3)
        finally:
            adapter._lock.release()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(outcomes, ['deadline-exceeded'])
        self.assertEqual(fake.requests, before)

    def test_tick_keeps_refresh_intervals_inside_windows_and_poll_floor(self):
        adapter, fake, clock = adapter_fixture()
        adapter.tick()
        for _ in range(610):
            clock.advance(1)
            adapter.tick()
        windows = {'/state': 10, '/effects/select': 10, '/panelLayout': 300, '/effects': 300}
        for resource, maximum in windows.items():
            times = [at for method, name, at in fake.requests if method == 'GET' and name == resource]
            self.assertGreaterEqual(len(times), 3)
            intervals = [b - a for a, b in zip(times, times[1:])]
            self.assertTrue(all(5 <= delta <= maximum for delta in intervals), (resource, intervals))
        self.assertEqual(fake.commands, [])

    def test_guard_failure_cancels_already_owned_output_before_refusing_new_frame(self):
        for obs, word in (({'external_sync': True}, 'syncing'), ({'guard_known': False}, 'sync-unknown')):
            adapter, fake, _ = adapter_fixture()
            warm(adapter)
            _call(adapter, 'apply_colours', frame(adapter))
            good = frame(adapter)
            writes = list(fake.commands)
            generation = adapter._generation
            adapter._obs = replace(adapter._obs, **obs)
            self.assertRefused(word, lambda: _call(adapter, 'apply_colours', good))
            self.assertGreater(adapter._generation, generation)
            self.assertIsNone(adapter.read_frame()['frame'])
            self.assertEqual(fake.commands, writes)
            self.assertTrue(adapter.dispatch_status().cancelled)

    def test_observation_capacity_preempts_next_write_after_contention(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        adapter._lane._lock.acquire()
        try:
            _call(adapter, 'refresh', 'health')
        finally:
            adapter._lane._lock.release()
        before = list(fake.commands)
        self.assertRefused('deadline-exceeded', lambda: _call(adapter, 'apply_colours', frame(adapter)))
        self.assertEqual(fake.commands, before)
        _call(adapter, 'refresh', 'health')
        _call(adapter, 'apply_colours', frame(adapter))
        self.assertTrue(fake.commands)

    def test_transport_pre_send_fence_includes_absolute_request_deadline(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        fake.before = lambda *_: clock.advance(3)
        before = list(fake.requests)
        self.assertRefused('deadline-exceeded', lambda: _call(adapter, 'set_power', False))
        self.assertEqual(fake.requests, before)
        self.assertEqual(fake.commands, [])
        self.assertFalse(adapter.observe().ambiguous)
        self.assertEqual(adapter.dispatch_status().outcome, 'not-sent')

    def test_write_timeout_is_bounded_and_deadline_includes_pre_adapter_queue(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        seen = []
        original = fake.request
        def request(*args, **kwargs):
            seen.append(kwargs['timeout'])
            return original(*args, **kwargs)
        fake.request = request
        receipt = clock().mono
        clock.advance(3)
        self.assertRefused('deadline-exceeded', lambda: _call(adapter, 'set_power', False, received_at=receipt))
        self.assertEqual(seen, [])
        self.assertTrue(adapter.dispatch_status().cancelled)
        _call(adapter, 'set_power', False)
        self.assertTrue(seen)
        self.assertTrue(all(30 < timeout <= 33 for timeout in seen))

    def test_tick_runs_reconciliation_while_stopped_offline_and_has_poll_floor(self):
        adapter, fake, clock = adapter_fixture()
        warm(adapter)
        fake.fault = 'timeout-after-write'
        self.assertRefused('ambiguous-command', lambda: _call(adapter, 'set_power', False))
        fake.fault = None
        fake.settled = False
        adapter.tick()
        barriers = len(fake.barriers)
        adapter.tick()
        self.assertEqual(len(fake.barriers), barriers)
        clock.advance(5)
        fake.settled = True
        adapter.tick()
        self.assertFalse(adapter.observe().ambiguous)
        self.assertIsNone(adapter.read_frame()['frame'])
        calls = len(fake.requests)
        adapter.tick()
        self.assertEqual(len(fake.requests), calls)


if __name__ == '__main__':
    unittest.main()
