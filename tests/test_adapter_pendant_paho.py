"""Real reviewed Paho against the gate's loopback broker, when importable."""

from dataclasses import replace
import json
import socket
import struct
import time
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from service.adapters.base import ColourFrame, DispatchContext, Moment, PlaySettings, Sample
from test_adapter_pendant import Fixture, Sock
from fakes.pendant_mqtt import Broker

try:
    import paho.mqtt as package
    import paho.mqtt.client as mqtt
except ImportError:
    package = mqtt = None


class Clock:
    def __init__(self):
        self.offset = 0

    def __call__(self):
        return Moment(time.time() + self.offset, time.monotonic() + self.offset)

    def advance(self, delta):
        self.offset += delta


class Wire(Sock):
    """In-memory socket sink; Paho still serializes/queues/writes its packets."""
    def __init__(self):
        super().__init__()
        self.packets = []

    def send(self, data):
        if self.closed:
            raise OSError(9, "closed fixture socket")
        self.packets.append(bytes(data))
        return len(data)

    def setblocking(self, value):
        pass


@unittest.skipUnless(mqtt is not None, "paho-mqtt not importable; install paho-mqtt==2.1.0 or ==2.2.0 for real queue tests")
class RealPahoQueueTests(unittest.TestCase):
    def setUp(self):
        # Both reviewed profiles have the same QoS-0 queue/loss/receipt semantics.
        if package.__version__ not in {"2.1.0", "2.2.0"}:
            self.skipTest("real queue profile requires paho-mqtt==2.1.0 or ==2.2.0")

    def client(self):
        client = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2, protocol=mqtt.MQTTv5)
        self.addCleanup(client._sock_close)
        return client

    def pump(self, client):
        # A controlled network writer gives deterministic asynchronous handoff,
        # without opening or binding any network socket.
        expired = Event()
        expires = time.monotonic() + 5
        def write():
            while time.monotonic() < expires:
                time.sleep(.005)
                client._packet_write()
                if client._thread_terminate and not client._out_packet:
                    return
            expired.set()
        client._thread = Thread(target=write, daemon=True)
        client._thread.start()
        self.addCleanup(lambda: self.assertFalse(expired.is_set(), "controlled Paho writer failed to retire within five seconds"))
        self.addCleanup(client.loop_stop)

    def test_real_publish_success_is_queued_until_packet_write_and_rc_four_is_not_queued(self):
        client = self.client()
        failed = client.publish("z2m/example/pendant-up/set", "{}", qos=0)
        self.assertEqual((int(failed.rc), len(client._out_packet)), (4, 0))
        with self.assertRaises(RuntimeError):
            failed.is_published()
        client._sock = wire = Wire()
        client._thread = object()  # select the real threaded queue path, no writer yet
        receipt = client.publish("z2m/example/pendant-up/set", "{}", qos=0)
        self.assertEqual(int(receipt.rc), 0)
        self.assertFalse(receipt.is_published())
        self.assertEqual(len(client._out_packet), 1)
        self.assertEqual(wire.packets, [])
        self.assertEqual(int(client._packet_write()), 0)
        self.assertTrue(receipt.is_published())
        self.assertEqual(len(wire.packets), 1)
        client._thread = None

    def test_real_reconnect_discards_queued_qos_zero_and_marks_receipt_lost(self):
        client = self.client()
        client.connect_async("127.0.0.1", 1883)
        client._sock = Wire()
        client._thread = object()
        receipt = client.publish("z2m/example/pendant-up/set", "{}", qos=0)
        with patch.object(client, "_create_socket", return_value=Wire()):
            self.assertEqual(int(client.reconnect()), 0)
        self.assertEqual((int(receipt.rc), receipt._published), (7, True))
        self.assertFalse(any(packet["command"] & 0xF0 == mqtt.PUBLISH for packet in client._out_packet))
        with self.assertRaises(RuntimeError):
            receipt.is_published()
        client._thread = None

    def test_adapter_quarantines_real_queued_publish_lost_on_reconnect_without_replay(self):
        f = Fixture(self).ready()
        frame = ColourFrame(0, PlaySettings(), (Sample("up", dict(ct=370)), Sample("down", dict(ct=370))))
        self.assertIsNone(f.call("apply_colours", frame).error)
        generation = f.adapter.snapshot().generation
        f.clock.advance(2)
        client = self.client()
        client.connect_async("127.0.0.1", 1883)
        client._sock = old_wire = Wire()
        # Select Paho's queued path with no network writer. Force loss between
        # local enqueue and adapter receipt inspection, without timing a socket.
        client.on_socket_register_write = lambda *_: None
        f.adapter._client = client
        new_wire = Wire()
        publish = client.publish
        queued = []

        def drop_queued(*args, **kwargs):
            receipt = publish(*args, **kwargs)
            queued.append((receipt, int(receipt.rc), receipt.is_published(), len(client._out_packet)))
            client._sock_close()
            with patch.object(client, "_create_socket", return_value=new_wire):
                client.reconnect()  # actual Paho marks the receipt lost and drops QoS 0
            return receipt

        with patch.object(client, "publish", side_effect=drop_queued) as attempted:
            result = f.call("apply_colours", frame)
        self.assertEqual(attempted.call_count, 1)  # lower lamp was never enqueued
        self.assertEqual(len(queued), 1)
        receipt, rc, published, queue_size = queued[0]
        self.assertEqual((rc, published, queue_size), (0, False, 1))
        self.assertEqual((int(receipt.rc), receipt._published), (7, True))
        with self.assertRaises(RuntimeError):
            receipt.is_published()
        self.assertEqual((result.outcome, result.error, result.cancelled, result.components),
                         ("uncertain", "ambiguous-command", True, ("uncertain", "not-sent")))
        self.assertIsNone(result.frame)
        self.assertIsNotNone(result.quarantine_epoch)
        self.assertEqual(f.adapter.snapshot().quarantine.epoch, result.quarantine_epoch)
        self.assertGreater(f.adapter.snapshot().generation, generation)
        self.assertIsNone(f.adapter.pendant_snapshot()["sent"])
        self.assertFalse(f.adapter._owned)
        self.assertTrue(old_wire.closed)
        self.assertTrue(new_wire.closed)
        self.assertEqual((old_wire.packets, new_wire.packets), ([], []))
        self.assertFalse(any(packet["command"] & 0xF0 == mqtt.PUBLISH for packet in client._out_packet))
        self.assertEqual(f.call("apply_colours", frame).error, "ambiguous-command")

        # Retirement is accounting only: rc=7's published flag is no successful
        # late handoff, and neither retirement nor reconciliation replays a look.
        self.assertIsNone(f.drain().error)
        record = f.adapter.snapshot().dispatches[-1]
        self.assertEqual((record.outcome, record.draining, record.late_reply), ("uncertain", False, False))
        self.assertIsNone(f.adapter._client)
        self.assertIsNotNone(f.adapter.snapshot().quarantine)
        f.clock.advance(f.adapter._window())
        self.assertIsNone(f.call("tick").error)
        replacement = f.client
        self.assertEqual(replacement.calls, [])
        self.assertIsNone(f.call("reconcile", epoch=result.quarantine_epoch).error)
        f.observation("up")
        f.observation("down")
        self.assertIsNone(f.call("reconcile", epoch=result.quarantine_epoch).error)
        self.assertIsNone(f.adapter.snapshot().quarantine)
        self.assertIsNone(f.adapter.pendant_snapshot()["sent"])
        self.assertFalse(f.adapter._owned)
        self.assertFalse(any(topic.endswith("/set") for topic, _, _ in replacement.calls))
        self.assertIsNone(f.call("tick").error)
        self.assertFalse(any(topic.endswith("/set") for topic, _, _ in replacement.calls))
        self.assertEqual((old_wire.packets, new_wire.packets), ([], []))

    def test_real_loop_retains_closed_socket_and_adapter_can_retire_it(self):
        f = Fixture(self).ready()
        f.uncertain()
        client = self.client()
        # A real closed descriptor drives Paho's actual select-error path.
        closed = socket.socket()
        closed.close()
        client._sock = closed
        result = []
        client._thread = Thread(target=lambda: result.append(client._loop(.001)))
        client._thread.start()
        client._thread.join(1)
        self.assertFalse(client._thread.is_alive())
        self.assertEqual(int(result[0]), 7)
        self.assertIs(client.socket(), closed)
        f.adapter._client = client
        self.assertIsNone(f.drain().error)
        self.assertIsNone(f.adapter._client)
        self.assertIsNone(f.adapter._drain)

    def test_adapter_reconciliation_waits_for_real_message_info_handoff(self):
        f = Fixture(self).ready()
        f.uncertain()
        epoch = f.adapter.snapshot().quarantine.epoch
        f.drain()
        f.clock.advance(f.adapter._window())
        f.call("tick")
        client = self.client()
        client._sock = wire = Wire()
        self.pump(client)
        f.adapter._client = client
        self.assertIsNone(f.call("reconcile", epoch=epoch).error)
        self.assertEqual(len(wire.packets), 2)
        for lamp in ("up", "down"):
            f.adapter._observe_state(lamp, dict(state="OFF", brightness=200, colour=dict(hue=30, sat=100)))
        self.assertIsNone(f.call("reconcile", epoch=epoch).error)
        self.assertIsNone(f.adapter.snapshot().quarantine)
        # Stop the controlled writer before adapter cleanup calls retirement.
        client.loop_stop()
        client._sock_close()

    def test_adapter_clean_close_uses_real_paho_disconnect_with_linger_disabled(self):
        f = Fixture(self).ready()
        client = self.client()
        client._sock = wire = Wire()
        client.on_disconnect = f.adapter._on_disconnect
        self.pump(client)
        f.adapter._client = client
        f.adapter._on_socket_open(client, None, wire)
        self.assertIsNone(f.call("set_power", False).error)
        f.adapter.close()
        self.assertEqual([packet[0] & 0xF0 for packet in wire.packets], [mqtt.PUBLISH, mqtt.PUBLISH, mqtt.DISCONNECT])
        self.assertEqual(wire.options[-1], (socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 0, 0)))
        self.assertTrue(wire.closed)
        self.assertIsNone(f.adapter._client)


@unittest.skipUnless(mqtt is not None, "paho-mqtt not importable; install paho-mqtt==2.1.0 or ==2.2.0 for real MQTT loopback tests")
class RealPahoTests(unittest.TestCase):
    def setUp(self):
        # Both reviewed profiles preserve socket/callback order and loop retirement.
        if package.__version__ not in {"2.1.0", "2.2.0"}:
            self.skipTest("real MQTT loopback profile requires paho-mqtt==2.1.0 or ==2.2.0")
        try:
            self.broker = Broker()
        except OSError as error:
            if error.errno in (1, 13):
                self.skipTest("sandbox denies loopback MQTT bind")
            raise
        self.addCleanup(self.broker.close)
        self.f = Fixture(self, clock=Clock())
        self.f.binding = replace(self.f.binding, port=self.broker.port)
        self.f.adapter._binding = self.f.binding
        self.flag = dict(arm=False, returned=False)
        flag = self.flag

        class Client(mqtt.Client):
            def publish(self, *args, **kwargs):
                receipt = super().publish(*args, **kwargs)
                if flag["arm"]:
                    flag["returned"] = True
                    flag["published_at_return"] = receipt._published
                return receipt

        self.f.adapter._mqtt_module = SimpleNamespace(Client=Client, MQTTv5=mqtt.MQTTv5,
            CallbackAPIVersion=mqtt.CallbackAPIVersion, SubscribeOptions=mqtt.SubscribeOptions)
        self.assertIsNone(self.f.call("refresh", "health").error)
        self.eventually(lambda: self.f.adapter._ready)
        self.client = self.f.adapter._client

    def eventually(self, condition, timeout=3):
        until = time.monotonic() + timeout
        while not condition() and time.monotonic() < until:
            time.sleep(.005)
        self.assertTrue(condition(), "loopback MQTT condition did not complete")

    def uncertain_inside_callback(self):
        entered, release = Event(), Event()
        self.addCleanup(release.set)
        def foreign():
            entered.set()
            release.wait(3)
        self.f.adapter.set_on_foreign(foreign)
        self.broker.send(self.f.binding.topics[0] + "/set", b'{"state":"OFF"}')
        self.assertTrue(entered.wait(2))
        self.flag["arm"] = True
        try:
            result = self.f.adapter.set_power(False,
                context=DispatchContext.from_receipt(self.f.clock(), lambda: not self.flag["returned"]))
            self.assertEqual(result.outcome, "uncertain")
            self.assertFalse(self.flag["published_at_return"])
        finally:
            self.flag["arm"] = False
            release.set()
        self.eventually(lambda: self.client._thread is None or not self.client._thread.is_alive())
        self.assertIsNotNone(self.client.socket())
        self.assertEqual(self.client.socket().fileno(), -1)
        self.f.adapter.set_on_foreign(self.f.on_foreign)
        return result.quarantine_epoch

    def test_abort_retires_retained_closed_socket_after_real_paho_callback_error(self):
        self.uncertain_inside_callback()
        self.f.clock.advance(34)
        self.assertIsNone(self.f.call("tick").error)
        self.assertIsNone(self.f.adapter._drain)
        self.assertIsNone(self.f.adapter._client)
        self.assertIsNotNone(self.f.adapter.snapshot().quarantine)
        self.assertEqual(self.f.call("set_power", True).error, "ambiguous-command")

    def test_recovery_waits_for_real_async_get_handoff_and_clears_after_device_reports(self):
        epoch = self.uncertain_inside_callback()
        self.f.clock.advance(34)
        self.assertIsNone(self.f.call("tick").error)
        self.f.clock.advance(self.f.adapter._window())
        self.assertIsNone(self.f.call("tick").error)
        self.eventually(lambda: self.f.adapter._ready)
        self.assertIsNone(self.f.call("reconcile", epoch=epoch).error)
        self.eventually(lambda: set(self.f.adapter._reports) == {"up", "down"})
        self.assertIsNone(self.f.call("reconcile", epoch=epoch).error)
        self.assertIsNone(self.f.adapter.snapshot().quarantine)
        self.assertTrue(self.f.adapter.snapshot().reconciliation.cleared_by_relaxation)
        self.assertEqual(sum(topic.endswith("/get") for _, topic, _ in self.broker.publishes), 2)
        self.assertFalse(any(topic.endswith("/set") for _, topic, _ in self.broker.publishes))

    def test_no_socket_rc_four_has_no_queue_and_is_not_sent(self):
        # Network loop is stopped before removing the socket, reproducing the
        # publish boundary between Paho's socket removal and its disconnect callback.
        self.client.loop_stop()
        self.client._sock_close()
        result = self.f.call("set_power", False)
        self.assertEqual((result.outcome, result.error, result.components),
            ("not-sent", "mqtt-disconnected", ("not-sent", "not-sent")))
        self.assertEqual(len(self.client._out_packet), 0)
        self.assertIsNone(self.f.adapter.snapshot().quarantine)

    def test_clean_close_preserves_completed_look_and_sends_mqtt_disconnect(self):
        self.assertIsNone(self.f.call("set_power", False).error)
        self.f.adapter.close()
        self.assertTrue(self.broker.disconnected.wait(2))
        self.assertEqual([json.loads(payload) for _, topic, payload in self.broker.publishes
                          if topic.endswith("/set")], [dict(state="OFF", transition=2)] * 2)
        self.assertIsNone(self.f.adapter._client)

    def test_real_broker_drop_reconnect_pauses_without_foreign_then_repaints(self):
        frame = ColourFrame(0, PlaySettings(), (Sample("up", dict(ct=370)), Sample("down", dict(ct=370))))
        self.assertIsNone(self.f.call("apply_colours", frame).error)
        # A local handoff can finish before the broker reads the lower packet.
        # This case drops an already-delivered frame; queued loss is tested above.
        self.eventually(lambda: sum(t.endswith("/set") for _, t, _ in self.broker.publishes) == 2)
        with patch.object(self.client, "publish", wraps=self.client.publish) as repaint:
            self.broker.drop()
            self.eventually(lambda: not self.f.adapter._ready)
            self.assertEqual(self.f.foreign, 0)
            self.assertEqual(self.f.adapter.pendant_snapshot()["mqtt"], "disconnected")
            self.assertIsNone(self.f.adapter.pendant_snapshot()["sent"])
            self.eventually(lambda: self.f.adapter._ready)
            self.assertIs(self.client, self.f.adapter._client)
            self.assertIsNone(self.f.adapter.snapshot().quarantine)
            self.assertEqual(repaint.call_count, 0)  # reconnect alone never repaints
            self.f.clock.advance(2)
            # The owning engine supplies the fresh frame, as on v2 reconnect.
            self.assertIsNone(self.f.call("apply_colours", frame).error)
            self.assertEqual(repaint.call_count, 2)
        self.eventually(lambda: sum(t.endswith("/set") for _, t, _ in self.broker.publishes) >= 4)
        self.assertEqual(self.f.foreign, 0)
        self.assertEqual(len(self.broker.subscribes), 2)
        self.assertTrue(all(json.loads(p)["state"] == "ON" for _, t, p in self.broker.publishes if t.endswith("/set")))


@unittest.skipUnless(mqtt is not None, "paho-mqtt not importable")
class ProductionPahoProfileTests(unittest.TestCase):
    def test_production_import_connects_subscribes_and_retires_on_loopback(self):
        # Do not inject mqtt_module: that seam bypasses the production version
        # and proxy guards. This must also run when the installed version is new.
        for recovery_profile in (False, True):
            with self.subTest(recovery_profile=recovery_profile):
                try:
                    broker = Broker()
                except OSError as error:
                    if error.errno in (1, 13):
                        self.skipTest("sandbox denies loopback MQTT bind")
                    raise
                self.addCleanup(broker.close)
                f = Fixture(self, clock=Clock(), recovery_profile=recovery_profile)
                f.adapter._binding = replace(f.binding, port=broker.port)
                f.adapter._mqtt_module = None
                callbacks = []
                for name in ("_on_socket_open", "_on_connect", "_on_subscribe", "_on_disconnect"):
                    original = getattr(f.adapter, name)
                    def callback(*args, _name=name, _original=original):
                        callbacks.append(_name)
                        return _original(*args)
                    setattr(f.adapter, name, callback)
                self.assertIsNone(f.call("refresh", "health").error)
                until = time.monotonic() + 3
                while not f.adapter._ready and time.monotonic() < until:
                    time.sleep(.005)
                self.assertTrue(f.adapter._ready, "production Paho did not reach SUBACK on loopback")
                self.assertEqual(callbacks[:3], ["_on_socket_open", "_on_connect", "_on_subscribe"])
                self.assertEqual(f.adapter.truth().state, "ready")
                self.assertEqual(f.adapter.pendant_snapshot()["mqtt"], "connected")
                self.assertEqual(broker.connects, 1)
                self.assertEqual(len(broker.subscribes[0]), 6)
                self.assertTrue(all(options == 4 for _, options in broker.subscribes[0]))  # QoS 0 + noLocal
                client = f.adapter._client
                self.assertTrue(client.suppress_exceptions)
                self.assertIsNone(client._logger)
                self.assertIsNone(client.on_log)
                self.assertEqual(client.max_queued_messages, 2)
                self.assertTrue(client._reconnect_on_failure)
                self.assertEqual((client._reconnect_min_delay, client._reconnect_max_delay), (1, 2))
                self.assertEqual(client.socket().getsockopt(socket.SOL_SOCKET, socket.SO_LINGER, 8),
                                 struct.pack("ii", 1, 0))
                self.assertIsNone(f.call("set_power", False).error)
                f.adapter.close()
                self.assertTrue(broker.disconnected.wait(2))
                self.assertIn("_on_disconnect", callbacks)
                self.assertIsNone(client._thread)
                self.assertIsNone(client.socket())
                self.assertIsNone(f.adapter._client)

    def test_no_socks_bypasses_proxy_discovery(self):
        self.assertIsNone(mqtt.socks)
        client = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2, protocol=mqtt.MQTTv5)
        with patch.object(mqtt.urllib.request, "getproxies", side_effect=AssertionError("proxy discovery")), patch.object(
                mqtt.urllib.request, "proxy_bypass", side_effect=AssertionError("proxy bypass lookup")):
            self.assertIsNone(client._get_proxy())


if __name__ == "__main__":
    unittest.main()
