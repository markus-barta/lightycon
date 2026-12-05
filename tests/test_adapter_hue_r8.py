"""Real-shape CLIP echoes, with synthetic identities and deterministic threads.

Fixtures reproduce the gate's event shapes, not captured household data.
Only the in-memory bridge and event worker are used; no device I/O.
"""

from copy import deepcopy
import json
from pathlib import Path
import threading
import unittest

from fakes.hue_bridge_fake import resource_id
from fakes.hue_calls import call as _call, last_result
import test_adapter_hue_r5 as r5


EVENTS = json.loads((Path(__file__).parent / "fixtures" / "hue-light-events.json").read_text())
CT_COMMAND = dict(on=dict(on=True), dimming=dict(brightness=78.7402),
                  color_temperature=dict(mirek=370), dynamics=dict(duration=2000))
XY_COMMAND = dict(on=dict(on=True), dimming=dict(brightness=78.7402),
                  color=dict(xy=dict(x=.31004, y=.32004)), dynamics=dict(duration=2000))


def light_event(shape, element):
    update = deepcopy(EVENTS[shape])
    update.update(id=element.light, id_v1=f"/lights/{element.id + 1}",
                  owner=dict(rid=element.device, rtype="device"))
    return update


class HueRealEchoTests(unittest.TestCase):
    setUp = r5.HueEchoTests.setUp

    def waiting_look(self, stream, update, *, foreign=False):
        before = len(self.fake.commands)
        _call(self.adapter, 'set_power', True, colour={"ct": 370})
        lock, queued, errors = threading.Lock(), threading.Event(), []
        class Lock:
            def acquire(inner, **kwargs):
                queued.set()
                return lock.acquire(**kwargs)
            def release(inner):
                lock.release()
        self.adapter._control_lock = Lock()
        def look():
            try:
                _call(self.adapter, 'set_power', True, colour={"ct": 400})
            except Exception as error:
                errors.append(getattr(error, "word", type(error).__name__))
        lock.acquire()
        worker = threading.Thread(target=look)
        worker.start()
        try:
            self.assertTrue(queued.wait(2), "look permit watchdog")
            if foreign:
                # First accept our echo in the same window. Merely cancelling
                # every event cannot satisfy this foreign-change regression.
                epoch = self.adapter._queue_epoch
                stream.publish(light_event("ct", self.adapter.binding.elements[0]))
                self.assertEqual(self.adapter._queue_epoch, epoch)
            stream.publish(update)
        finally:
            lock.release()
            worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, ["deadline-exceeded"] if foreign else [])
        self.assertEqual(len(self.fake.commands) - before, 3 if foreign else 6)

    def correlate(self, fields, update, *, own=True, delay=0, kind="update"):
        self.adapter._commands.clear()
        self.adapter._remember_command(99, resource_id(200), fields)
        self.fake.clock.advance(delay)
        before = self.adapter._generation
        self.fake.event(self.bridge, update, kind=kind)
        if own:
            self.assertEqual(self.adapter._generation, before)
        else:
            self.assertGreater(self.adapter._generation, before)

    def test_real_stop_completes_all_three_members_five_times(self):
        stream = r5.LiveEvents(self, self.fake, self.bridge, 15)
        def echo(method, path):
            if method == "PUT":
                element = next(e for e in self.adapter.binding.elements if path.endswith(e.light))
                stream.publish(light_event("stop", element))
        self.fake.after_request = echo
        for repeat in range(5):
            with self.subTest(repeat=repeat):
                before = len(self.fake.commands)
                _call(self.adapter, 'set_power', False)
                commands = self.fake.commands[before:]
                self.assertEqual([c.element for c in commands], [0, 1, 2])
                self.assertTrue(all(c.fields["on"]["on"] is False for c in commands))
                self.assertEqual(last_result(self.adapter).outcome, "accepted")

    def test_real_ct_look_completes_all_three_members_five_times(self):
        stream = r5.LiveEvents(self, self.fake, self.bridge, 15)
        def echo(method, path):
            if method == "PUT":
                element = next(e for e in self.adapter.binding.elements if path.endswith(e.light))
                stream.publish(light_event("ct", element))
        self.fake.after_request = echo
        for repeat in range(5):
            with self.subTest(repeat=repeat):
                before = len(self.fake.commands)
                _call(self.adapter, 'set_power', True, colour={"ct": 370}, stop=True)
                self.assertEqual([c.element for c in self.fake.commands[before:]], [0, 1, 2])
                self.assertEqual(last_result(self.adapter).outcome, "accepted")

    def test_real_echo_preserves_waiting_look_five_times(self):
        stream = r5.LiveEvents(self, self.fake, self.bridge, 5)
        for repeat in range(5):
            with self.subTest(repeat=repeat):
                self.waiting_look(stream, light_event("ct", self.adapter.binding.elements[0]))

    def test_real_foreign_change_discards_waiting_look_five_times(self):
        stream = r5.LiveEvents(self, self.fake, self.bridge, 10)
        for repeat in range(5):
            with self.subTest(repeat=repeat):
                update = light_event("ct", self.adapter.binding.elements[0])
                update["on"]["on"] = False
                self.waiting_look(stream, update, foreign=True)

    def test_real_foreign_change_aborts_remaining_stop_members(self):
        stream = r5.LiveEvents(self, self.fake, self.bridge, 2)
        update = light_event("stop", self.adapter.binding.elements[0])
        update["on"]["on"] = True
        def changed(method, path):
            if method == "PUT":
                epoch = self.adapter._look_epoch
                stream.publish(light_event("stop", self.adapter.binding.elements[0]))
                self.assertEqual(self.adapter._look_epoch, epoch)
                stream.publish(update)
        self.fake.after_request = changed
        with self.assertRaises(r5.AdapterError) as raised:
            _call(self.adapter, 'set_power', False)
        self.assertEqual(raised.exception.word, "sync-unknown")
        self.assertEqual(len(self.fake.commands), 1)

    def test_metadata_is_ignored_but_owner_must_still_match_binding(self):
        update = light_event("stop", self.adapter.binding.elements[0])
        update.update(metadata=dict(name="Test light"), service_id=resource_id(100),
                      product_data=dict(function="mixed"))
        self.correlate(dict(on=dict(on=False)), update)
        update["owner"]["rid"] = resource_id(999)
        self.correlate(dict(on=dict(on=False)), update, own=False)

    def test_metadata_only_update_does_not_cancel_without_a_command(self):
        before = self.adapter._generation
        self.fake.event(self.bridge, dict(id=resource_id(200), type="light", id_v1="/lights/1",
                                         metadata=dict(name="Test light")))
        self.assertEqual(self.adapter._generation, before)

    def test_complete_real_ct_and_xy_shapes_are_own_echoes(self):
        for command, shape in ((CT_COMMAND, "ct"), (XY_COMMAND, "xy")):
            with self.subTest(shape=shape):
                self.correlate(command, light_event(shape, self.adapter.binding.elements[0]))

    def test_sparse_derived_ct_companions_are_own_echoes(self):
        for fields in (dict(color_temperature=dict(mirek_valid=True)),
                       dict(color=dict(xy=dict(x=.4596, y=.4105))),
                       dict(color=dict(gamut_type="C")),
                       dict(effects=dict(status="no_effect")),
                       dict(dynamics=dict(status="none", speed=0.0, speed_valid=False))):
            with self.subTest(fields=fields):
                self.correlate(CT_COMMAND, dict(id=resource_id(200), type="light", **fields))

    def test_bridge_quantisation_is_bounded_per_state_field(self):
        cases = (
            (CT_COMMAND, dict(dimming=dict(brightness=78.74)), True),
            (CT_COMMAND, dict(dimming=dict(brightness=78.745)), True),
            (CT_COMMAND, dict(dimming=dict(brightness=78.75)), False),
            (CT_COMMAND, dict(color_temperature=dict(mirek=369)), True),
            (CT_COMMAND, dict(color_temperature=dict(mirek=372)), False),
            (XY_COMMAND, dict(color=dict(xy=dict(x=.3101, y=.32))), True),
            (XY_COMMAND, dict(color=dict(xy=dict(x=.311, y=.32))), False),
        )
        for command, fields, own in cases:
            with self.subTest(fields=fields, own=own):
                self.correlate(command, dict(id=resource_id(200), type="light", **fields), own=own)

    def test_derived_ct_xy_tolerance_is_bounded_on_both_coordinates(self):
        # Local Planckian point for the synthetic 370-mirek command. Move one
        # coordinate at a time so neither coordinate can hide a wider bound.
        derived = dict(x=.4591, y=.4106)
        for coordinate in ("x", "y"):
            for delta, own in ((-.0021, False), (.0021, False),
                               (-.0019, True), (.0019, True)):
                with self.subTest(coordinate=coordinate, delta=delta, own=own):
                    xy = dict(derived)
                    xy[coordinate] += delta
                    update = dict(id=resource_id(200), type="light", color=dict(xy=xy))
                    self.correlate(CT_COMMAND, update, own=own)

    def test_brightness_echo_must_remain_in_zero_to_one_hundred_range(self):
        # These out-of-range reports are inside the .005 quantisation bound,
        # so numerical proximity alone must not accept them at either end.
        for wanted, actual, own in ((0, 0, True), (0, .001, True),
                                    (0, -.001, False), (100, 100, True),
                                    (100, 99.999, True), (100, 100.001, False)):
            with self.subTest(wanted=wanted, actual=actual, own=own):
                self.correlate(dict(dimming=dict(brightness=wanted)),
                               dict(id=resource_id(200), type="light",
                                    dimming=dict(brightness=actual)), own=own)

    def test_unknown_light_state_cancels_with_or_without_a_matching_echo(self):
        for state in (dict(content_configuration=dict(source="synthetic")),
                      dict(future_state={}), dict(future_state=None)):
            for shape in (None, "ct"):
                with self.subTest(state=state, shape=shape):
                    update = (dict(id=resource_id(200), type="light") if shape is None
                              else light_event(shape, self.adapter.binding.elements[0]))
                    update.update(state)
                    self.correlate(CT_COMMAND, update, own=False)

    def test_companions_cannot_hide_a_persons_state_change(self):
        changes = (
            dict(on=dict(on=False)),
            dict(dimming=dict(brightness=65)),
            dict(color_temperature=dict(mirek=400, mirek_valid=True)),
            dict(color_temperature=dict(mirek=370, mirek_valid=False)),
            dict(color=dict(xy=dict(x=.2, y=.3))),
            dict(effects=dict(status="candle")),
            dict(effects_v2=dict(status=dict(effect="candle"))),
            dict(effects_v2=dict(status=dict(effect="no_effect", parameters=dict(speed=.5)))),
            dict(dynamics=dict(status="dynamic_palette")),
            dict(gradient=dict(points=[dict(color=dict(xy=dict(x=.4, y=.3)))])),
            dict(alert=dict(action="breathe")),
            dict(signaling=dict(signal="on_off")),
            dict(powerup=dict(preset="safety")),
            dict(dimming=dict(brightness=78.74, unexpected_state=1)),
        )
        for change in changes:
            with self.subTest(change=change):
                update = light_event("ct", self.adapter.binding.elements[0])
                update.update(change)
                self.correlate(CT_COMMAND, update, own=False)

    def test_uncommanded_state_cannot_ride_on_a_matching_echo(self):
        for fields in (dict(dimming=dict(brightness=80)),
                       dict(color_temperature=dict(mirek=370, mirek_valid=True)),
                       dict(color=dict(xy=dict(x=.4596, y=.4105)))):
            with self.subTest(fields=fields):
                update = light_event("stop", self.adapter.binding.elements[0])
                update.update(fields)
                self.correlate(dict(on=dict(on=False), dynamics=dict(duration=2000)), update, own=False)

    def test_changed_topology_capabilities_still_cancel_and_invalidate_layout(self):
        update = dict(id=resource_id(200), type="light", gradient=dict(pixel_count=99))
        self.correlate(CT_COMMAND, update, own=False)
        self.assertTrue(self.adapter._layout_invalid)

    def test_command_resource_window_and_event_kind_remain_required(self):
        for identity, delay, kind in ((201, 0, "update"), (200, 5, "update"), (200, 0, "delete")):
            with self.subTest(identity=identity, delay=delay, kind=kind):
                update = light_event("ct", self.adapter.binding.elements[0])
                update["id"] = resource_id(identity)
                update.pop("owner")
                self.correlate(CT_COMMAND, update, delay=delay, kind=kind, own=False)

    def test_fields_must_match_one_command_not_a_union_of_recent_commands(self):
        self.adapter._remember_command(1, resource_id(200), CT_COMMAND)
        self.adapter._remember_command(2, resource_id(200),
            dict(on=dict(on=False), dimming=dict(brightness=50), color_temperature=dict(mirek=400)))
        update = light_event("ct", self.adapter.binding.elements[0])
        update["dimming"]["brightness"] = 50
        before = self.adapter._generation
        self.fake.event(self.bridge, update)
        self.assertGreater(self.adapter._generation, before)

    def test_malformed_state_values_cannot_match(self):
        for fields in (dict(on=dict(on=1)), dict(dimming=dict(brightness=True)),
                       dict(dimming=dict(brightness="78.74")),
                       dict(color_temperature=dict(mirek_valid=1)),
                       dict(color=dict(xy=dict(x=.4596))), dict(color=None)):
            with self.subTest(fields=fields):
                self.correlate(CT_COMMAND, dict(id=resource_id(200), type="light", **fields), own=False)


if __name__ == "__main__":
    unittest.main()
