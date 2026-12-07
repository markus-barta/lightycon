"""SKY conformance, custody, recovery, wire codecs and TEST-ONLY loopback TLS.

No device discovery or real-light access. Socket cases skip only bind EPERM
outside CI; set SKY_REQUIRE_LOOPBACK=1 to require them. No openssl at test time.
"""

from copy import deepcopy
from functools import partial
from sky_test_support import call as sky_call, method as sky_method, request as sky_request
from dataclasses import replace
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import ssl
import struct
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from service.adapters.base import AdapterConfig, AdapterError, ColourFrame, PlaySettings, Sample, revision
from service.adapters.lametric_sky import (
    AbortEvidence, DispatchOutcome, Exchange, HTTPSTransport, LaMetricSkyAdapter,
    OwnerKeyFile, PrivateState, Reply, SKY_SETTLE_SECONDS, SkyBudget, START_BODY,
    BACKOFF_RESET_SECONDS, MAX_MONITORS, MAX_PRIVATE_STATE_BYTES, MAX_RECOVERY_JOURNAL, _BoundedFile,
    _display, _stream, _valid_target, lmsp_packet, recovery_window, rgb888, warning_code,
)
from service.adapters.memory import ManualClock
from test_adapter_interface import AdapterConformance, ErrorAssertions

sys.path.insert(0, str(Path(__file__).parent / "fakes"))
from lametric_sky_fake import FakeWire, SkyFake, stream_fixture


class SkyFixture(ErrorAssertions):
    def make_adapter(self, clock, listed_only=False, *, idle_status="standby"):
        temporary = tempfile.TemporaryDirectory(prefix="sky-test-only-")
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        directory.chmod(0o700)
        key = directory / "owner-key-test-only"
        key.write_bytes(b"TEST-ONLY-PUBLIC-SYNTHETIC-DEVICE-KEY\n")
        key.chmod(0o600)
        state = directory / "state"
        state.mkdir(mode=0o700)
        transport = SkyFake(clock, idle_status=idle_status)
        self.fake, self.key, self.state_path = transport, key, state
        self.warnings = []
        self.cancellations = []
        self.foreign_ends = []
        self.recovery_logs = []
        adapter = LaMetricSkyAdapter(AdapterConfig("sky", "lametric-sky", listed_only=listed_only),
                    key_file=key, state_directory=state, transport=transport, clock=clock,
                    budget=SkyBudget(clock, clock.advance), warn=self.warnings.append,
                    end_foreign=self.foreign_ends.append, recovery_log=self.recovery_logs.append,
                    cancel=lambda: self.cancellations.append(True))
        self.adapter = adapter
        return adapter

    def ready(self, *, idle_status="standby"):
        self.clock = ManualClock()
        adapter = self.make_adapter(self.clock, idle_status=idle_status)
        sky_call(adapter, 'refresh', "health")
        sky_call(adapter, 'refresh', "layout")
        return adapter

    def frame(self, *, brightness=80):
        layout = self.adapter.read_layout()
        return ColourFrame(.125, PlaySettings(brightness=brightness), tuple(
            Sample(p["id"], {"hue": 90, "sat": 100}) for p in layout.path["points"]), layout.revision)

    def mutation(self, operation="start", *, deadline=None):
        path = "/api/v2/device/stream/" + operation
        return partial(sky_request, self.adapter)("PUT", path, deepcopy(START_BODY) if operation == "start" else {},
                     target={"status": "receiving" if operation == "start" else "stopped"}, deadline=deadline)


class SkyConformance(SkyFixture, AdapterConformance, unittest.TestCase):
    """Runs the existing mixin verbatim against the production adapter boundary."""


class CustodyTests(SkyFixture, unittest.TestCase):
    def test_missing_and_rejected_key_are_needs_secret(self):
        adapter = self.ready()
        frame = self.frame()
        self.key.rename(self.key.with_name("saved-test-only"))
        adapter.invalidate("health")
        sky_call(adapter, 'refresh', "health")
        self.assertEqual(adapter.truth().state, "needs-secret")
        self.assertRefused("needs-secret", lambda: sky_call(adapter, 'apply_colours', frame))
        self.assertFalse(adapter.pairing_status())
        self.assertRefused("needs-secret", sky_method(adapter, 'pairing_start'))

    def test_key_file_strict_modes_symlink_fifo_and_bounds(self):
        self.ready()
        for mode in (0o644, 0o400, 0o660):
            self.key.chmod(mode)
            self.assertRefused("needs-secret", lambda: OwnerKeyFile(self.key).read())
        self.key.chmod(0o600)
        for value in (b"", b"bad\r\n", b"bad\nline", b"x" * 4097, b"bad\x00key"):
            self.key.write_bytes(value)
            self.assertRefused("needs-secret", lambda: OwnerKeyFile(self.key).read())
        self.key.write_bytes(b"TEST-ONLY-SYNTHETIC")
        link = self.key.with_name("symlink-test-only")
        link.symlink_to(self.key)
        self.assertRefused("needs-secret", lambda: OwnerKeyFile(link).read())
        fifo = self.key.with_name("fifo-test-only")
        os.mkfifo(fifo, 0o600)
        self.assertRefused("needs-secret", lambda: OwnerKeyFile(fifo).read())
        hardlink = self.key.with_name("hardlink-test-only")
        os.link(self.key, hardlink)
        self.assertRefused("needs-secret", lambda: OwnerKeyFile(self.key).read())

    def test_repr_projections_and_exceptions_do_not_expose_secret(self):
        adapter = self.ready()
        material = "TEST-ONLY-PUBLIC-SYNTHETIC-DEVICE-KEY"
        public = repr((adapter, adapter._key, adapter._key.read(), adapter.truth(), adapter.read_layout(),
                       adapter.read_effects(), adapter.read_frame(), self.fake.commands))
        self.assertNotIn(material, public)
        self.fake.fault, self.fake.fault_operation = "unauthorized", "read-device"
        adapter.invalidate("health")
        sky_call(adapter, 'refresh', "health")
        self.assertNotIn(material, repr(adapter.last_outcome))
        self.assertNotIn(material, json.dumps(adapter.truth().connection))

    def test_auth_failure_and_certificate_mismatch_have_distinct_words(self):
        for fault in ("unauthorized", "forbidden"):
            adapter = self.ready()
            self.fake.fault = fault
            adapter.invalidate("health")
            sky_call(adapter, 'refresh', "health")
            self.assertEqual(adapter.truth().connection["blocked"], "needs-secret")
        adapter = self.ready()
        self.fake.fingerprint = "a" * 64
        count = len(self.fake.commands)
        adapter.invalidate("health")
        sky_call(adapter, 'refresh', "health")
        self.assertEqual(adapter.truth().connection["blocked"], "not-paired")
        self.assertEqual(len(self.fake.commands), count)  # pin checked before auth

    def test_tofu_saved_only_after_successful_model_validation(self):
        self.clock = ManualClock()
        adapter = self.make_adapter(self.clock)
        self.fake.model = "sa8"
        sky_call(adapter, 'refresh', "health")
        self.assertFalse(adapter.pairing_status())
        self.assertFalse((self.state_path / "sky-state.json").exists())
        self.fake.model = "sa5"
        self.clock.advance(1)
        adapter.invalidate("health")
        sky_call(adapter, 'refresh', "health")
        self.assertTrue(adapter.pairing_status())
        path = self.state_path / "sky-pin.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(path.read_text())["pin"], self.fake.fingerprint)

    def test_corrupt_state_keeps_pin_and_rebuilds_after_one_recovery_cycle(self):
        adapter = self.ready()
        adapter._state.update()
        path = self.state_path / "sky-state.json"
        path.write_text('{"version":2}')
        restored = self.make_restored()
        self.assertTrue(restored.observe().ambiguous)
        self.assertRefused("ambiguous-command", lambda: sky_call(restored, 'set_power', False))
        self.assertEqual(path.read_text(), '{"version":2}')
        sky_call(restored, 'refresh', "health")
        self.assertFalse(sky_call(restored, 'maintenance'))
        self.clock.advance(5)
        self.assertTrue(sky_call(restored, 'maintenance'))
        self.assertFalse(restored.observe().ambiguous)
        self.assertTrue(PrivateState(self.state_path).trusted)
        pin = json.loads((self.state_path / "sky-pin.json").read_text())
        self.assertEqual(pin["pin"], self.fake.fingerprint)

    def test_duplicate_recovery_keys_are_not_trusted(self):
        self.ready()
        self.adapter._state.update()
        path = self.state_path / "sky-state.json"
        original = path.read_text()
        path.write_text(original[:-1] + ',"pending":null}')
        self.assertFalse(PrivateState(self.state_path).trusted)

    def test_invalid_backoff_metadata_is_untrusted_and_never_resets_silently(self):
        adapter = self.ready()
        path = self.state_path / "sky-state.json"
        for field, value in (("k", True), ("k", -1), ("last_suspicion", -1),
                             ("epoch", True), ("journal", [{"raw": "unreviewed"}])):
            with self.subTest(field=field, value=value):
                candidate = deepcopy(adapter._state.data)
                candidate["recovery"][field] = value
                encoded = json.dumps(candidate)
                path.write_text(encoded)
                state = PrivateState(self.state_path)
                self.assertFalse(state.trusted)
                self.assertRefused("persistence-failed", lambda: state.update(pending=None))
                self.assertEqual(path.read_text(), encoded)

    def make_restored(self):
        return LaMetricSkyAdapter(AdapterConfig("sky", "lametric-sky"), key_file=self.key,
                    state_directory=self.state_path, transport=self.fake, clock=self.clock,
                    budget=SkyBudget(self.clock, self.clock.advance))

    def test_state_directory_and_destination_symlink_fail_closed(self):
        self.ready()
        self.state_path.chmod(0o755)
        self.assertFalse(PrivateState(self.state_path).trusted)
        self.state_path.chmod(0o700)
        link = self.state_path.with_name("state-link")
        link.symlink_to(self.state_path)
        self.assertFalse(PrivateState(link).trusted)

    def test_journal_is_durable_before_the_write(self):
        adapter = self.ready()
        original = self.fake.run
        observed = []
        def guarded(exchange, method, path, body, secret, pin, timeout):
            if method == "PUT":
                record = json.loads((self.state_path / "sky-state.json").read_text())
                observed.append(record["pending"])
            return original(exchange, method, path, body, secret, pin, timeout)
        self.fake.run = guarded
        self.mutation()
        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0]["target"], {"status": "receiving"})
        self.assertFalse(observed[0]["aborted"])
        self.assertRegex(observed[0]["dispatch"], r"^[0-9a-f]{32}$")
        self.assertIsNone(json.loads((self.state_path / "sky-state.json").read_text())["pending"])

    def test_fsync_failure_prevents_transmission(self):
        adapter = self.ready()
        count = len(self.fake.commands)
        with patch("service.adapters.lametric_sky.os.fsync", side_effect=OSError("synthetic")):
            self.assertRefused("internal", self.mutation)
        self.assertEqual(len(self.fake.commands), count)
        self.clock.advance(5)
        self.assertTrue(sky_call(adapter, 'maintenance'))
        self.assertFalse(adapter.observe().ambiguous)
        sky_call(adapter, 'start_stream')
        self.assertEqual(self.fake.commands[-1].operation, "write-start")


class ProtocolTests(SkyFixture, unittest.TestCase):
    def test_display_reporting_range_preserves_writable_limits(self):
        for brightness in (0, 1, 2, 67, 100):
            with self.subTest(brightness=brightness):
                display = {"brightness": brightness, "brightness_mode": "manual",
                           "on": False, "type": "full_rgb",
                           "brightness_limit": {"min": 2, "max": 100},
                           "brightness_range": {"min": 0, "max": 100}}
                self.assertEqual(_display(display), {"brightness": brightness, "brightness_mode": "manual",
                                                    "minimum": 2, "maximum": 100})

    def test_firmware_off_display_retains_on_off_and_writes_limit_minimum(self):
        self.clock = ManualClock()
        adapter = self.make_adapter(self.clock)
        self.fake.display.update(brightness=0, brightness_mode="manual", on=False, type="full_rgb",
                                 brightness_limit={"min": 2, "max": 100},
                                 brightness_range={"min": 0, "max": 100})
        for surface in ("health", "layout"):
            self.assertIsNone(sky_call(adapter, 'refresh', surface).error)
        self.assertEqual(adapter.truth().state, "ready")
        self.assertEqual(adapter.read_layout().status, "ready")
        self.assertEqual(adapter._display, {"brightness": 0, "brightness_mode": "manual",
                                           "minimum": 2, "maximum": 100})
        self.assertTrue(adapter.capabilities().on_off)
        self.assertFalse(adapter.observe().external_sync)
        self.assertIsNone(adapter._state.data["owned"])
        self.assertFalse(any(c.operation.startswith("write-") for c in self.fake.commands))
        sky_call(adapter, 'set_power', False)
        self.assertEqual(self.fake.display["brightness"], 2)
        self.assertEqual(adapter._state.data["saved"], {"brightness": 0, "brightness_mode": "manual"})
        self.assertTrue(adapter.capabilities().on_off)
        self.assertEqual([c.operation for c in self.fake.commands][-2:], ["write-display", "read-display"])

    def test_display_rejects_brightness_outside_reporting_range(self):
        for brightness, reporting_range in ((81, {"min": 0, "max": 80}),
                                            (4, {"min": 5, "max": 100})):
            with self.subTest(brightness=brightness):
                self.assertRefused("unsupported", lambda: _display({
                    "brightness": brightness, "brightness_mode": "manual",
                    "brightness_limit": {"min": 2, "max": 100}, "brightness_range": reporting_range}))

    def test_display_rejects_malformed_reporting_range_or_writable_limits(self):
        for field in ("brightness_range", "brightness_limit"):
            for bounds in (None, [], {}, {"min": False, "max": 100}, {"min": 0.5, "max": 100},
                           {"min": -1, "max": 100}, {"min": 2, "max": 1}, {"min": 0, "max": 101}):
                with self.subTest(field=field, bounds=bounds):
                    display = {"brightness": 67, "brightness_mode": "manual",
                               "brightness_limit": {"min": 2, "max": 100},
                               "brightness_range": {"min": 0, "max": 100}}
                    display[field] = bounds
                    self.assertRefused("unsupported", lambda: _display(display))

    def test_display_falls_back_to_the_only_available_bounds(self):
        for field in ("brightness_limit", "brightness_range"):
            with self.subTest(field=field):
                display = {"brightness": 2, "brightness_mode": "manual", field: {"min": 2, "max": 100}}
                self.assertEqual(_display(display), {"brightness": 2, "brightness_mode": "manual",
                                                    "minimum": 2, "maximum": 100})
                display["brightness"] = 0
                self.assertRefused("unsupported", lambda: _display(display))

    def test_firmware_standby_shape_is_ready_with_256_pixel_points(self):
        adapter = self.ready()
        self.fake.stream = stream_fixture()
        self.fake.display.update(brightness_limit={"min": 2, "max": 100},
                                 brightness_range={"min": 0, "max": 100},
                                 height=8, width=32, on=False, type="full_rgb")
        adapter.invalidate("layout")
        result = sky_call(adapter, 'refresh', "layout")
        self.assertIsNone(result.error)
        self.assertEqual(adapter.truth().state, "ready")
        layout = adapter.read_layout()
        self.assertEqual(layout.status, "ready")
        self.assertEqual(layout.geometry, {"type": "lametric-sky", "pixel": {"width": 32, "height": 8},
                         "triangle": None, "tiles": None, "fidelity": "canvas"})
        self.assertEqual(len(layout.path["points"]), 256)
        self.assertEqual(adapter._stream, {"width": 32, "height": 8, "port": 9999, "status": "stopped"})
        self.assertFalse(adapter.observe().external_sync)
        self.assertFalse(self.foreign_ends)

    def test_start_receiving_stop_idle_keeps_internal_status_words(self):
        for idle in ("standby", "stopped"):
            with self.subTest(idle=idle):
                adapter = self.ready(idle_status=idle)
                self.assertEqual(self.fake.stream["status"], idle)
                self.assertEqual(adapter._stream["status"], "stopped")
                sky_call(adapter, 'start_stream')
                self.assertEqual(self.fake.stream["status"], "receiving")
                self.assertIsNotNone(adapter._session)
                self.assertIsNotNone(adapter._state.data["owned"])
                sky_call(adapter, 'refresh', "current")
                self.assertEqual(adapter._stream["status"], "receiving")
                self.assertFalse(adapter.observe().external_sync)
                sky_call(adapter, 'stop_stream')
                self.assertEqual(self.fake.stream["status"], idle)
                self.assertEqual(adapter.last_outcome.classification, "accepted")
                self.assertIsNone(adapter._state.data["owned"])
                self.assertIsNone(adapter._state.data["pending"])
                self.assertIsNone(adapter._session)
                adapter.invalidate("current")
                sky_call(adapter, 'refresh', "current")
                self.assertEqual(adapter._stream["status"], "stopped")
                self.assertEqual(adapter._desired["status"], "stopped")
                self.assertFalse(adapter.observe().external_sync)
                self.assertFalse(adapter.observe().ambiguous)
                self.assertFalse(self.foreign_ends)

    def test_standby_is_device_input_only_and_cannot_confirm_start(self):
        self.assertFalse(_valid_target({"status": "standby"}))
        for status in ("stopped", "receiving"):
            self.assertTrue(_valid_target({"status": status}))
        data = {"canvas": {"fill_type": "scale", "render_mode": "pixel"},
                "port": 9999, "session_id": "0" * 32, "status": "standby"}
        path = "/api/v2/device/stream/start"
        reply = Reply(200, {"success": {"path": path, "data": data}})
        self.assertEqual(LaMetricSkyAdapter._validate("PUT", path, reply),
                         ("uncertain", "device-unreachable"))

    def test_unknown_stream_status_is_unsupported(self):
        for status in ("unknown", "idle", "", None, True, [], {}):
            with self.subTest(status=status):
                adapter = self.ready()
                self.fake.stream["status"] = status
                self.assertRefused("unsupported", lambda: _stream(self.fake.stream))
                adapter.invalidate("layout")
                result = sky_call(adapter, 'refresh', "layout")
                self.assertEqual(result.error, "unsupported")
                self.assertEqual(adapter.read_layout().reason, "invalid-layout")
                self.assertIsNone(adapter._stream)
                # The refused observation invalidates the cache; controls keep
                # their existing cache-stale guard and cannot send a write.
                self.assertRefused("cache-stale", lambda: sky_call(adapter, 'start_stream'))
                self.assertFalse(any(c.operation.startswith("write-") for c in self.fake.commands))
        for operation in ("start", "stop"):
            path = "/api/v2/device/stream/" + operation
            data = {"status": "unknown"}
            reply = Reply(200, {"success": {"path": path, "data": data}})
            self.assertEqual(LaMetricSkyAdapter._validate("PUT", path, reply)[0], "uncertain")

    def test_standby_metadata_does_not_relax_stream_bounds(self):
        for field, values in (("protocol", ("other", None)), ("version", ("2.0", None)),
                              ("port", (0, 65536, True)), ("width", (0, 4097, True)),
                              ("height", (0, 4097, True))):
            for value in values:
                with self.subTest(field=field, value=value):
                    stream = stream_fixture()
                    target = stream["canvas"]["pixel"]["size"] if field in ("width", "height") else stream
                    target[field] = value
                    self.assertRefused("unsupported", lambda: _stream(stream))
        self.assertRefused("layout-size-limit", lambda: _stream(stream_fixture(width=65, height=64)))
        self.assertEqual(_stream(stream_fixture(width=4096, height=1))["width"], 4096)
        self.assertEqual(_stream(stream_fixture(width=1, height=4096))["height"], 4096)

    def test_center_pixel_has_zero_position(self):
        adapter = self.ready()
        self.fake.stream["canvas"]["pixel"]["size"] = {"width": 1, "height": 1}
        self.clock.advance(5)
        sky_call(adapter, 'refresh', "layout")
        self.assertEqual(adapter.read_layout().path["points"], [
            {"id": "pixel:0:0", "x": .5, "y": .5, "position": 0, "placed": "device"}])

    def test_packet_exact_36_byte_little_endian_header(self):
        payload = bytes(range(12))
        packet = lmsp_packet("00112233445566778899aabbccddeeff", 2, 2, payload)
        self.assertEqual(len(packet), 48)
        self.assertEqual(packet[:36], bytes.fromhex(
            "6c6d7370 0100 00112233445566778899aabbccddeeff 00 00 01 00 0000 0000 0200 0200 0c00"))
        self.assertEqual(packet[36:], payload)
        for session, width, height, data in (("z"*32, 2, 2, payload), ("0"*32, True, 2, payload),
                                             ("0"*32, 2, 2, payload[:-1])):
            self.assertRefused("bad-request", lambda: lmsp_packet(session, width, height, data))

    def test_canvas_geometry_centers_order_aspect_and_limits(self):
        adapter = self.ready()
        layout = adapter.read_layout()
        self.assertEqual(layout.geometry, {"type": "lametric-sky", "pixel": {"width": 2, "height": 2},
                         "triangle": None, "tiles": None, "fidelity": "canvas"})
        self.assertEqual([(p["id"], p["position"]) for p in layout.path["points"]],
                         [("pixel:1:0", .125), ("pixel:1:1", .375),
                          ("pixel:0:1", .625), ("pixel:0:0", .875)])
        self.fake.stream["canvas"]["pixel"]["size"] = {"width": 64, "height": 64}
        self.clock.advance(5)
        sky_call(adapter, 'refresh', "layout")
        self.assertEqual(adapter.read_layout().reason, "size-limit")
        self.assertFalse(adapter.capabilities().spatial)

    def test_udp_transposes_path_order_to_row_major_and_scales_once(self):
        adapter = self.ready()
        layout = adapter.read_layout()
        colours = {"pixel:0:0": {"hue": 0, "sat": 100}, "pixel:1:0": {"hue": 120, "sat": 100},
                   "pixel:0:1": {"hue": 240, "sat": 100}, "pixel:1:1": {"hue": 0, "sat": 0}}
        frame = ColourFrame(.2, PlaySettings(brightness=50),
                            tuple(Sample(p["id"], colours[p["id"]]) for p in layout.path["points"]), layout.revision)
        result = sky_call(adapter, 'apply_colours', frame)
        self.assertEqual(self.fake.packets[-1][1][36:], bytes((128,0,0, 0,128,0, 0,0,128, 128,128,128)))
        self.assertEqual(result["sent"]["confirmation"], "handoff")
        self.assertEqual([c.operation for c in self.fake.commands].count("write-start"), 1)
        self.assertFalse(any(c.operation == "write-display" for c in self.fake.commands))
        self.clock.advance(.1)
        sky_call(adapter, 'apply_colours', frame)
        self.assertEqual([c.operation for c in self.fake.commands].count("write-start"), 1)

    def test_rgb_hs_and_inherited_ct_vectors(self):
        self.assertEqual(rgb888({"hue": 0, "sat": 100}, 100), bytes((255, 0, 0)))
        self.assertEqual(rgb888({"hue": 180, "sat": 100}, 50), bytes((0, 128, 128)))
        self.assertEqual(rgb888({"ct": 370}, 100), bytes((255, 173, 89)))
        self.assertEqual(rgb888({"ct": 153}, 100), bytes((255, 249, 255)))

    def test_frames_at_most_ten_per_second_and_no_udp_uncertainty(self):
        adapter = self.ready()
        frame = self.frame()
        sky_call(adapter, 'apply_colours', frame)
        self.assertRefused("deadline-exceeded", lambda: sky_call(adapter, 'apply_colours', frame))
        self.clock.advance(.05)
        self.assertRefused("deadline-exceeded", lambda: sky_call(adapter, 'apply_colours', frame))
        self.clock.advance(.049)
        self.assertRefused("deadline-exceeded", lambda: sky_call(adapter, 'apply_colours', frame))
        self.clock.advance(.001)
        sky_call(adapter, 'apply_colours', frame)
        self.assertFalse(adapter.observe().ambiguous)
        for _ in range(10):
            self.clock.advance(.1)
            sky_call(adapter, 'apply_colours', frame)
        times = [at for at, _ in self.fake.packets]
        self.assertTrue(all(b-a >= .1-1e-10 for a,b in zip(times, times[1:])))
        self.clock.advance(.1)
        self.fake.udp_ok = False
        self.assertRefused("device-unreachable", lambda: sky_call(adapter, 'apply_colours', frame))
        self.assertFalse(adapter.observe().ambiguous)

    def test_approximate_off_readback_and_start_restore_private_brightness(self):
        adapter = self.ready()
        sky_call(adapter, 'apply_colours', self.frame())
        self.fake.display["brightness_limit"] = {"min": 5, "max": 90}
        self.clock.advance(5)
        sky_call(adapter, 'refresh', "current")
        sky_call(adapter, 'set_power', False)
        self.assertEqual(self.fake.stream["status"], "standby")
        self.assertEqual(self.fake.display["brightness"], 5)
        self.assertEqual(self.fake.display["brightness_mode"], "manual")
        self.assertEqual(adapter._state.data["saved"], {"brightness": 67, "brightness_mode": "manual"})
        operations = [c.operation for c in self.fake.commands]
        off = operations.index("write-stop")
        self.assertEqual(operations[off:off+3], ["write-stop", "write-display", "read-display"])
        self.clock.advance(1)
        sky_call(adapter, 'set_power', True, colour={"hue": 0, "sat": 100})
        self.assertEqual(self.fake.display["brightness"], 67)
        self.assertIsNone(adapter._state.data["saved"])
        self.assertEqual([c.operation for c in self.fake.commands][-3:],
                         ["write-display", "read-display", "write-start"])
        self.assertIsNone(adapter.read_frame()["frame"])

    def test_default_and_off_do_not_depend_on_public_layout(self):
        adapter = self.ready()
        adapter._layout = None
        sky_call(adapter, 'set_power', False)
        self.clock.advance(1)
        sky_call(adapter, 'set_power', True)
        self.assertTrue(self.fake.packets)

    def test_auto_mode_off_uses_manual_minimum_and_restores_stored_brightness(self):
        adapter = self.ready()
        self.fake.display["brightness_mode"] = "auto"
        self.clock.advance(5)
        sky_call(adapter, 'refresh', "current")
        sky_call(adapter, 'set_power', False)
        self.assertEqual(self.fake.display["brightness_mode"], "manual")
        self.assertEqual(self.fake.display["brightness"], 1)
        self.assertEqual(adapter._state.data["saved"], {"brightness": 67, "brightness_mode": "auto"})
        sky_call(adapter, 'set_power', True)
        self.assertEqual(self.fake.display["brightness"], 67)
        self.assertEqual(self.fake.display["brightness_mode"], "auto")

    def test_scheduled_start_restores_brightness_before_first_evaluated_frame(self):
        adapter = self.ready()
        sky_call(adapter, 'set_power', False)
        intent = adapter.capture_intent()
        sky_call(adapter, 'start_stream', intent=intent)
        self.assertEqual(self.fake.display["brightness"], 67)
        self.assertEqual(self.fake.stream["status"], "receiving")
        self.assertFalse(self.fake.packets)
        sky_call(adapter, 'apply_colours', self.frame(), intent=intent)
        self.assertEqual(len(self.fake.packets), 1)
        self.assertEqual([c.operation for c in self.fake.commands][-3:],
                         ["write-display", "read-display", "write-start"])

    def test_display_application_reply_does_not_need_to_repeat_read_only_ranges(self):
        adapter = self.ready()
        run = self.fake.run
        def partial_display(exchange, method, path, body, secret, pin, timeout):
            reply = run(exchange, method, path, body, secret, pin, timeout)
            if method == "PUT" and path.endswith("/display"):
                reply.body["success"]["data"] = dict(body)
            return reply
        self.fake.run = partial_display
        sky_call(adapter, 'set_power', False)
        self.assertFalse(adapter.observe().ambiguous)
        self.assertEqual(self.fake.display["brightness"], 1)

    def test_playback_end_stops_only_our_stream_without_a_display_look(self):
        adapter = self.ready()
        sky_call(adapter, 'apply_colours', self.frame())
        count = len(self.fake.commands)
        sky_call(adapter, 'stop_stream')
        self.assertEqual([c.operation for c in self.fake.commands][count:], ["write-stop"])
        self.assertEqual(self.fake.display["brightness"], 67)
        self.assertIsNone(adapter.read_frame()["frame"])
        sky_call(adapter, 'stop_stream')
        self.assertEqual([c.operation for c in self.fake.commands][count:], ["write-stop"])

    def test_off_readback_mismatch_disables_on_off(self):
        adapter = self.ready()
        self.fake.display_writes_effective = False
        self.assertRefused("unsupported", lambda: sky_call(adapter, 'set_power', False))
        self.assertFalse(adapter.capabilities().on_off)

    def test_invalid_display_disables_off_but_retains_canvas_colour(self):
        adapter = self.ready()
        self.fake.display = {"brightness": "unverifiable"}
        self.clock.advance(5)
        sky_call(adapter, 'refresh', "layout")
        self.assertFalse(adapter.capabilities().on_off)
        self.assertTrue(adapter.capabilities().colour)
        self.assertTrue(adapter.capabilities().spatial)
        self.assertRefused("unsupported", lambda: sky_call(adapter, 'set_power', False))
        sky_call(adapter, 'apply_colours', self.frame())
        self.assertTrue(self.fake.packets)

    def test_http_one_per_second_includes_all_readbacks(self):
        adapter = self.ready()
        sky_call(adapter, 'set_power', False)
        sky_call(adapter, 'set_power', True)
        times = [command.at for command in self.fake.commands]
        self.assertTrue(all(b-a >= 1-1e-10 for a,b in zip(times, times[1:])))

    def test_default_native_brightness_is_scaled_once(self):
        adapter = self.ready()
        sky_call(adapter, 'set_power', True, colour={"hue": 0, "sat": 0}, brightness=1)
        self.assertEqual(self.fake.packets[-1][1][36:], b"\x01" * 12)

    def test_brightness_divergence_cancels_without_restoration(self):
        adapter = self.ready()
        sky_call(adapter, 'apply_colours', self.frame())
        self.fake.display["brightness"] = 23
        self.clock.advance(5)
        sky_call(adapter, 'refresh', "current")
        self.assertIsNone(adapter.read_frame()["frame"])
        self.assertTrue(self.cancellations)
        self.assertFalse(any(c.operation == "write-display" for c in self.fake.commands))
        self.assertEqual(self.foreign_ends, [{"reason": "foreign", "look": "none"}])

    def test_cancelled_intent_cannot_dispatch_a_queued_frame(self):
        adapter = self.ready()
        frame = self.frame()
        intent = adapter.capture_intent()
        sky_call(adapter, 'set_power', False)
        count = len(self.fake.commands)
        self.assertRefused("deadline-exceeded", lambda: sky_call(adapter, 'apply_colours', frame, intent=intent))
        self.assertEqual(len(self.fake.commands), count)
        self.assertFalse(self.fake.packets)

    def test_canvas_size_change_cancels_and_refuses_old_layout(self):
        adapter = self.ready()
        frame = self.frame()
        sky_call(adapter, 'apply_colours', frame)
        self.fake.stream["canvas"]["pixel"]["size"] = {"width": 3, "height": 2}
        self.clock.advance(5)
        sky_call(adapter, 'refresh', "current")
        self.assertEqual(adapter.read_layout().reason, "invalid-layout")
        self.assertRefused("unsupported", lambda: sky_call(adapter, 'apply_colours', frame))
        self.assertIsNone(adapter.read_frame()["frame"])

    def test_sky_network_binding_cannot_select_plain_http_or_nonstandard_remote_port(self):
        for address, port in (("http://192.0.2.1", 4343), ("device.example", 4343),
                              ("192.0.2.1", 8080), ("192.0.2.1", True)):
            self.assertRefused("bad-request", lambda: HTTPSTransport(address, port=port))

    def test_poll_floor_and_explicit_invalidation(self):
        adapter = self.ready()
        count = len(self.fake.commands)
        observed = adapter.observe()
        sky_call(adapter, 'refresh', "health")
        self.assertTrue(adapter.observation_skipped)
        self.assertEqual(len(self.fake.commands), count)
        self.assertEqual(adapter.observe(), observed)
        adapter.invalidate("health")
        sky_call(adapter, 'refresh', "health")
        self.assertEqual(len(self.fake.commands), count + 1)

    def test_foreign_stream_never_stopped_or_overwritten(self):
        adapter = self.ready()
        self.fake.stream["status"] = "receiving"
        self.clock.advance(5)
        sky_call(adapter, 'refresh', "current")
        self.assertTrue(adapter.observe().external_sync)
        count = len(self.fake.commands)
        self.assertRefused("syncing", lambda: sky_call(adapter, 'set_power', False))
        self.assertRefused("syncing", lambda: sky_call(adapter, 'apply_colours', self.frame()))
        self.assertEqual(len(self.fake.commands), count)
        self.assertTrue(self.cancellations)
        self.assertEqual(self.foreign_ends, [])
        self.assertIsNone(adapter.last_end)

    def test_observed_idle_cancels_lost_session_without_compensating_write(self):
        for idle in ("standby", "stopped"):
            with self.subTest(idle=idle):
                adapter = self.ready(idle_status=idle)
                sky_call(adapter, 'apply_colours', self.frame())
                self.fake.stream["status"] = idle
                count = len(self.fake.commands)
                self.clock.advance(5)
                sky_call(adapter, 'refresh', "current")
                self.assertEqual(adapter._stream["status"], "stopped")
                self.assertFalse(adapter.observe().external_sync)
                self.assertIsNone(adapter._state.data["owned"])
                self.assertIsNone(adapter._session)
                self.assertIsNone(adapter.read_frame()["frame"])
                self.assertEqual([c.operation for c in self.fake.commands[count:]], ["read-stream", "read-display"])
                self.assertEqual(self.foreign_ends, [{"reason": "foreign", "look": "none"}])
                self.assertIn("ownership-lost", self.warnings)

    def test_effects_unsupported_and_warning_allowlist(self):
        adapter = self.ready()
        self.assertEqual((adapter.read_effects().status, adapter.read_effects().reason),
                         ("unsupported", "not-supported"))
        self.assertFalse(adapter.capabilities().effects)
        self.assertRefused("unsupported", lambda: sky_call(adapter, 'play_effect', "sky:"+"a"*64, PlaySettings()))
        self.assertEqual(warning_code("raw device identifier or message"), "unknown-warning")
        self.assertEqual(warning_code({"untrusted": "value"}), "unknown-warning")

    def test_control_error_precedence_also_applies_to_unsupported_effects(self):
        adapter = self.ready()
        adapter._quarantine()
        adapter._obs = replace(adapter._obs, external_sync=True)
        self.assertRefused("syncing", lambda: sky_call(adapter, 'play_effect', "unused", PlaySettings()))
        adapter._obs = replace(adapter._obs, external_sync=False)
        self.assertRefused("ambiguous-command", lambda: sky_call(adapter, 'play_effect', "unused", PlaySettings()))

    def test_listed_only_has_zero_transport_or_local_cancellation(self):
        self.clock = ManualClock()
        adapter = self.make_adapter(self.clock, True)
        for surface in ("health", "layout", "current", "effect-list"):
            sky_call(adapter, 'refresh', surface)
        self.assertRefused("listed-only", lambda: sky_call(adapter, 'set_power', False))
        self.assertEqual((self.fake.commands, self.fake.packets, self.cancellations), ([], [], []))
        self.assertEqual(adapter.read_layout().reason, "listed-only")


class RecoveryTests(SkyFixture, unittest.TestCase):
    def observe_display(self, brightness):
        self.fake.display["brightness"] = brightness
        self.adapter.invalidate("current")
        sky_call(self.adapter, 'refresh', "current")

    def cleared_display(self, brightness):
        adapter = self.adapter
        self.fake.fault, self.fake.fault_operation = "malformed", "write-display"
        target = {"brightness": brightness, "brightness_mode": "manual"}
        self.assertRefused("ambiguous-command", lambda: partial(sky_request, adapter)(
            "PUT", "/api/v2/device/display", target, target=target))
        self.fake.fault = None
        self.fake.display["brightness"] = 67
        self.clock.advance(max(0, adapter._recovery_after - self.clock().mono))
        self.assertTrue(sky_call(adapter, 'maintenance'))
        return adapter._monitors[-1]

    def test_http_response_file_interface_and_shared_read_bound(self):
        stream = io.BufferedReader(io.BytesIO(b"abcdefgh"))
        with patch("service.adapters.lametric_sky.MAX_RAW_BYTES", 8):
            wrapper = _BoundedFile(stream)
        self.assertFalse(wrapper.closed)
        self.assertEqual(wrapper.peek(1), b"abcdefgh")
        self.assertEqual(wrapper.peek(1), b"abcdefgh")
        self.assertEqual(wrapper.read1(2), b"ab")
        buffer = bytearray(3)
        self.assertEqual(wrapper.readinto(buffer), 3)
        self.assertEqual(buffer, b"cde")
        self.assertEqual(wrapper.readline(), b"fgh")
        self.assertEqual(wrapper.read(), b"")
        wrapper.flush()
        wrapper.close()
        self.assertTrue(wrapper.closed)
        for operation in (lambda file: file.read(), lambda file: file.read1(),
                          lambda file: file.readinto(bytearray(9)), lambda file: file.peek()):
            with self.subTest(operation=operation):
                with patch("service.adapters.lametric_sky.MAX_RAW_BYTES", 8):
                    file = _BoundedFile(io.BufferedReader(io.BytesIO(b"x" * 9)))
                with self.assertRaises(ValueError):
                    operation(file)
                file.close()

    def test_abort_uses_raw_tcp_shutdown_without_mutating_tls_state(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        with context.wrap_socket(socket.socket(), do_handshake_on_connect=False) as wire:
            exchange = Exchange()
            exchange.worker_id = threading.get_ident()
            exchange.attach(wire)
            # An unconnected TLS socket has no live SSL object. Install a
            # sentinel so the shutdown spy can prove the TCP call preserves it.
            tls_state = wire._sslobj = object()
            def raw_shutdown(actual, direction):
                self.assertIs(actual._sslobj, tls_state)
            with patch.object(ssl.SSLSocket, "shutdown", side_effect=AssertionError("TLS shutdown")):
                with patch.object(socket.socket, "shutdown", side_effect=raw_shutdown) as shutdown:
                    self.assertTrue(exchange.abort().verified)
                    shutdown.assert_called_once_with(wire, socket.SHUT_RD)
            self.assertIsNone(wire._sslobj)  # close, rather than shutdown, tears down TLS
            self.assertIsNotNone(tls_state)

    def test_abort_wait_is_outside_exchange_mutex(self):
        exchange = Exchange()
        exchange.attach(FakeWire())
        def wait(_):
            acquired = exchange.lock.acquire(blocking=False)
            self.assertTrue(acquired)
            if acquired:
                exchange.lock.release()
            return False
        with patch.object(exchange.done, "wait", side_effect=wait):
            self.assertTrue(exchange.abort().fallback_close)

    def test_backoff_windows_double_cap_and_never_shorten_normal_window(self):
        self.assertEqual([recovery_window(k) for k in range(9)],
                         [5, 10, 20, 40, 80, 160, 320, 600, 600])
        self.assertEqual(recovery_window(2**62), 600)
        self.assertEqual([recovery_window(k, 900) for k in (0, 1, 10, 2**62)], [900] * 4)

    def test_repeated_recovery_uses_two_four_eight_times_s_and_new_start_works(self):
        adapter = self.ready()
        for k, brightness in enumerate((10, 20, 30), 1):
            self.cleared_display(brightness)
            self.observe_display(brightness)
            suspicion = self.clock().mono
            record = adapter._state.data["recovery"]
            self.assertEqual(record["k"], k)
            self.assertEqual(record["last_suspicion"], self.clock().wall)
            self.assertEqual(record["epoch"], adapter._epoch)
            self.assertEqual(adapter._recovery_after, suspicion + 2**k * SKY_SETTLE_SECONDS)
            self.clock.advance(2**k * SKY_SETTLE_SECONDS - .001)
            count = len(self.fake.commands)
            self.assertFalse(sky_call(adapter, 'maintenance'))
            self.assertEqual(len(self.fake.commands), count)
            self.clock.advance(.001)
            self.assertTrue(sky_call(adapter, 'maintenance'))
            self.assertFalse(adapter.observe().ambiguous)
            self.assertIsNone(adapter.read_frame()["frame"])
            self.assertIsNone(adapter._session)
        adapter.invalidate("health")
        sky_call(adapter, 'refresh', "health")
        sky_call(adapter, 'start_stream')
        self.assertIsNotNone(adapter._session)

    def test_unchanged_observations_and_reclearance_never_repeat_same_suspicion(self):
        adapter = self.ready()
        self.cleared_display(10)
        self.observe_display(10)
        epoch = adapter._epoch
        for _ in range(3):
            self.observe_display(10)
        self.assertEqual(adapter._epoch, epoch)
        self.clock.advance(10)
        self.assertTrue(sky_call(adapter, 'maintenance'))
        self.observe_display(10)
        self.observe_display(67)
        self.observe_display(10)
        self.assertEqual(adapter._state.data["recovery"]["k"], 1)
        self.assertEqual(self.warnings.count("suspected-late-write"), 1)
        self.assertTrue(adapter._monitors[0]["baseline"])

    def test_clearance_matching_target_is_baseline_until_a_new_transition(self):
        adapter = self.ready()
        self.cleared_display(10)
        # A second independent write clears with its target already observed.
        target = {"brightness": 20, "brightness_mode": "manual"}
        self.fake.fault, self.fake.fault_operation = "malformed", "write-display"
        self.assertRefused("ambiguous-command", lambda: partial(sky_request, adapter)(
            "PUT", "/api/v2/device/display", target, target=target))
        self.fake.fault = None
        self.clock.advance(5)
        self.assertTrue(sky_call(adapter, 'maintenance'))
        self.observe_display(20)
        self.assertEqual(adapter._state.data["recovery"]["k"], 0)
        self.observe_display(67)
        self.observe_display(20)
        self.assertEqual(adapter._state.data["recovery"]["k"], 1)

    def test_suspicion_during_running_window_supersedes_epoch_and_wait(self):
        adapter = self.ready()
        self.cleared_display(10)
        self.cleared_display(20)
        self.observe_display(10)
        first_epoch, first_deadline = adapter._epoch, adapter._recovery_after
        self.clock.advance(2)
        self.observe_display(20)
        self.assertGreater(adapter._epoch, first_epoch)
        self.assertEqual(adapter._state.data["recovery"]["k"], 2)
        self.assertEqual(adapter._recovery_after, self.clock().mono + 20)
        self.clock.advance(max(0, first_deadline - self.clock().mono))
        self.assertFalse(sky_call(adapter, 'maintenance'))
        self.clock.advance(max(0, adapter._recovery_after - self.clock().mono))
        self.assertTrue(sky_call(adapter, 'maintenance'))

    def test_newer_suspicion_racing_clearance_keeps_new_epoch_quarantined(self):
        adapter = self.ready()
        self.cleared_display(10)
        self.cleared_display(20)
        self.observe_display(10)
        self.clock.advance(10)
        old_epoch = adapter._epoch
        update = adapter._state.update
        fired = False
        def raced(**changes):
            nonlocal fired
            result = update(**changes)
            if "monitor" in changes and not fired:
                fired = True
                adapter._check_ownership(dict(adapter._stream),
                                         dict(adapter._display, brightness=20))
            return result
        adapter._state.update = raced
        self.assertFalse(sky_call(adapter, 'maintenance'))
        self.assertTrue(fired)
        self.assertGreater(adapter._epoch, old_epoch)
        self.assertTrue(adapter.observe().ambiguous)
        self.assertIsNotNone(adapter._state.data["pending"])
        self.assertEqual(adapter._state.data["recovery"]["k"], 2)

    def test_running_suspicion_ends_foreign_none_without_any_output(self):
        adapter = self.ready()
        self.cleared_display(10)
        sky_call(adapter, 'apply_colours', self.frame())
        self.assertIsNotNone(adapter.read_frame()["frame"])
        before = len(self.fake.commands), len(self.fake.packets)
        self.observe_display(10)
        self.assertEqual(self.foreign_ends, [{"reason": "foreign", "look": "none"}])
        self.assertEqual(adapter.last_end, self.foreign_ends[0])
        self.assertIsNone(adapter._session)
        self.assertIsNone(adapter.read_frame()["frame"])
        self.assertEqual([command.operation for command in self.fake.commands[before[0]:]],
                         ["read-stream", "read-display"])
        self.assertEqual(len(self.fake.packets), before[1])
        self.assertIsNotNone(PrivateState(self.state_path).data["owned"])
        self.clock.advance(max(0, adapter._recovery_after - self.clock().mono))
        adapter.invalidate("health")
        sky_call(adapter, 'refresh', "health")
        self.assertFalse(sky_call(adapter, 'maintenance'))  # recovery stop, never a look
        self.assertEqual(self.fake.commands[-1].operation, "write-stop")
        self.assertEqual(len(self.fake.packets), before[1])
        self.clock.advance(max(0, adapter._recovery_after - self.clock().mono))
        self.assertTrue(sky_call(adapter, 'maintenance'))
        self.assertEqual(adapter._state.data["recovery"]["k"], 1)

    def test_suspicion_preserves_unfinished_effective_work_until_verified_close(self):
        adapter = self.ready()
        self.cleared_display(10)
        self.clock.advance(1)
        self.fake.fault, self.fake.fault_operation = "wait", "write-start"
        self.assertRefused("ambiguous-command", lambda: self.mutation(deadline=self.clock().mono + .3))
        context = adapter._active
        pending = deepcopy(adapter._state.data["pending"])
        self.assertFalse(pending["aborted"])
        adapter._check_ownership(dict(adapter._stream), dict(adapter._display, brightness=10))
        self.assertEqual(adapter._state.data["pending"], pending)
        self.assertEqual(context["epoch"], adapter._epoch)
        self.clock.advance(10)
        self.assertFalse(sky_call(adapter, 'maintenance'))  # backoff alone cannot retire a live write
        self.assertTrue(adapter._abort_context(context).verified)
        self.assertTrue(context["job"].done.is_set())
        self.assertTrue(adapter._state.data["pending"]["aborted"])
        self.fake.fault = None
        self.fake.stream["status"] = "stopped"
        self.clock.advance(max(0, adapter._recovery_after - self.clock().mono))
        self.assertTrue(sky_call(adapter, 'maintenance'))
        self.assertIsNone(adapter._state.data["pending"])
        self.assertIsNone(adapter._session)

    def test_backoff_epoch_and_consumed_baseline_persist_with_fresh_clock(self):
        adapter = self.ready()
        self.cleared_display(10)
        self.observe_display(10)
        record = deepcopy(adapter._state.data["recovery"])
        clock = ManualClock(wall=self.clock().wall + 500000, mono=0)
        self.fake.clock = clock
        restored = LaMetricSkyAdapter(AdapterConfig("sky", "lametric-sky"), key_file=self.key,
                   state_directory=self.state_path, transport=self.fake, clock=clock,
                   budget=SkyBudget(clock, clock.advance))
        self.assertEqual(restored._state.data["recovery"], record)
        self.assertEqual(restored._epoch, adapter._epoch)
        self.assertEqual(restored._recovery_after, 10)
        self.assertEqual(restored._last_suspicion, 0)
        sky_call(restored, 'refresh', "health")
        sky_call(restored, 'refresh', "current")
        self.assertEqual(restored._state.data["recovery"]["k"], 1)
        self.assertFalse(sky_call(restored, 'maintenance'))
        clock.advance(10)
        self.assertTrue(sky_call(restored, 'maintenance'))
        self.assertEqual(restored._state.data["recovery"]["k"], 1)
        self.assertIsNone(restored._session)

    def test_backoff_resets_after_twenty_four_hours_of_monotonic_quiet(self):
        adapter = self.ready()
        self.cleared_display(10)
        self.observe_display(10)
        last = adapter._last_suspicion
        epoch = adapter._epoch
        self.clock.advance(BACKOFF_RESET_SECONDS - .001)
        adapter._reset_backoff()
        self.assertEqual(adapter._state.data["recovery"]["k"], 1)
        self.clock.advance(.001)
        adapter._reset_backoff()
        self.assertEqual(adapter._state.data["recovery"]["k"], 0)
        self.assertIsNone(adapter._state.data["recovery"]["last_suspicion"])
        self.assertEqual(adapter._epoch, epoch)
        self.assertGreaterEqual(self.clock().mono - last, BACKOFF_RESET_SECONDS)

    def test_suspicions_have_bounded_sanitized_log_and_durable_journal(self):
        adapter = self.ready()
        for index in range(MAX_RECOVERY_JOURNAL + 2):
            self.cleared_display(10)
            self.observe_display(10)
            self.clock.advance(max(0, adapter._recovery_after - self.clock().mono))
            self.assertTrue(sky_call(adapter, 'maintenance'))
        entries = adapter._state.data["recovery"]["journal"]
        self.assertEqual(len(entries), MAX_RECOVERY_JOURNAL)
        self.assertEqual(len(self.recovery_logs), MAX_RECOVERY_JOURNAL + 2)
        self.assertTrue(all(entry.keys() == {"code", "light", "k", "epoch"}
                            for entry in self.recovery_logs))
        self.assertTrue(all(entry["code"] == "suspected-late-write" and entry["light"] == "sky"
                            for entry in self.recovery_logs))
        self.assertTrue(PrivateState(self.state_path).trusted)
        self.assertLessEqual((self.state_path / "sky-state.json").stat().st_size, MAX_PRIVATE_STATE_BYTES)

    def test_full_monitor_history_keeps_every_live_watch_until_expiry(self):
        adapter = self.uncertain_closed()
        self.clock.advance(5)
        adapter._monitors = [dict(target={"brightness": 10, "brightness_mode": "manual"},
                                 dispatch=f"{index:032x}", baseline=False, consumed=False,
                                 until=self.clock().mono + 600)
                             for index in range(MAX_MONITORS)]
        self.assertFalse(sky_call(adapter, 'maintenance'))
        self.assertEqual(len(adapter._monitors), MAX_MONITORS)
        self.assertTrue(adapter.observe().ambiguous)
        self.clock.advance(601)
        self.assertTrue(sky_call(adapter, 'maintenance'))
        self.assertEqual(len(adapter._monitors), 1)
        self.assertTrue(PrivateState(self.state_path).trusted)

    def test_journal_delay_cannot_consume_the_reserved_response_budget_and_still_send(self):
        adapter = self.ready()
        self.clock.advance(1)
        update = adapter._state.update
        count = len(self.fake.commands)
        def delayed(**changes):
            result = update(**changes)
            if changes.get("pending") and not changes["pending"]["aborted"]:
                self.clock.advance(2.8)
            return result
        adapter._state.update = delayed
        self.assertRefused("deadline-exceeded", self.mutation)
        self.assertEqual(adapter.last_outcome.classification, "not sent")
        self.assertEqual(len(self.fake.commands), count)
        self.assertFalse(adapter.observe().ambiguous)

    def test_accepted_stream_start_and_failed_udp_are_a_known_partial_batch(self):
        adapter = self.ready()
        self.fake.udp_ok = False
        self.assertRefused("device-unreachable", lambda: sky_call(adapter, 'apply_colours', self.frame()))
        self.assertEqual(adapter.last_batch.classification, "known partial result")
        self.assertFalse(adapter.observe().ambiguous)
        self.assertIsNone(adapter.read_frame()["frame"])

    def test_abort_fallback_is_reported_as_such(self):
        exchange = Exchange()
        exchange.attach(FakeWire())
        with patch.object(exchange.done, "wait", return_value=False):
            evidence = exchange.abort()
        self.assertTrue(evidence.fallback_close)
        self.assertTrue(evidence.verified)

    def test_abort_evidence_requires_observed_zero_linger(self):
        wire = FakeWire()
        wire.getsockopt = lambda *_: struct.pack("ii", 0, 0)
        exchange = Exchange()
        exchange.worker_id = threading.get_ident()
        exchange.attach(wire)
        evidence = exchange.abort()
        self.assertTrue(evidence.descriptor_closed)
        self.assertFalse(evidence.linger_zero)
        self.assertFalse(evidence.verified)

    def test_abort_evidence_reads_linger_at_close_not_attach(self):
        wire = FakeWire()
        exchange = Exchange()
        exchange.worker_id = threading.get_ident()
        exchange.attach(wire)
        wire.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 0, 0))
        evidence = exchange.abort()
        self.assertTrue(evidence.descriptor_closed)
        self.assertFalse(evidence.verified)
        self.assertFalse(evidence.linger_zero)

    def test_abort_from_request_thread_never_waits_on_itself(self):
        exchange = Exchange()
        exchange.worker_id = threading.get_ident()
        exchange.attach(FakeWire())
        with patch.object(exchange.done, "wait", side_effect=AssertionError("self-wait")):
            self.assertTrue(exchange.abort().verified)

    def test_abort_on_real_descriptor_without_network_requires_zero_linger(self):
        # No bind/connect: still pins the real-socket-only graceful-FIN mutant.
        wire = socket.socket()
        exchange = Exchange()
        exchange.worker_id = threading.get_ident()
        exchange.attach(wire)
        evidence = exchange.abort()
        self.assertTrue(evidence.verified)
        self.assertTrue(evidence.linger_zero)
        self.assertTrue(evidence.descriptor_closed)

    def test_not_sent_failure_never_quarantines(self):
        adapter = self.ready()
        self.fake.fault = "before-send"
        self.assertRefused("device-unreachable", self.mutation)
        self.assertEqual(adapter.last_outcome.classification, "not sent")
        self.assertFalse(adapter.observe().ambiguous)
        self.assertIsNone(adapter._state.data["pending"])

    def test_malformed_write_is_uncertain_but_read_is_not(self):
        adapter = self.ready()
        self.fake.fault, self.fake.fault_operation = "malformed", "read-device"
        adapter.invalidate("health")
        sky_call(adapter, 'refresh', "health")
        self.assertFalse(adapter.observe().ambiguous)
        self.fake.fault_operation = "write-start"
        self.assertRefused("ambiguous-command", self.mutation)
        self.assertTrue(adapter.observe().ambiguous)
        self.assertEqual(adapter.last_outcome.classification, "uncertain")

    def test_lost_reply_is_uncertain_and_restart_preserves_it(self):
        adapter = self.ready()
        self.fake.fault, self.fake.fault_operation = "after-send", "write-start"
        self.assertRefused("ambiguous-command", self.mutation)
        self.assertTrue(adapter.observe().ambiguous)
        restored = LaMetricSkyAdapter(AdapterConfig("sky", "lametric-sky"), key_file=self.key,
                   state_directory=self.state_path, transport=self.fake, clock=self.clock,
                   budget=SkyBudget(self.clock, self.clock.advance))
        self.assertTrue(restored.observe().ambiguous)
        self.assertIsNone(restored.read_frame()["frame"])
        self.assertFalse(sky_call(restored, 'maintenance'))

    def test_pending_private_state_survives_nonphysical_config_flags(self):
        adapter = self.ready()
        self.fake.fault, self.fake.fault_operation = "after-send", "write-start"
        self.assertRefused("ambiguous-command", self.mutation)
        saved = deepcopy(adapter._state.data)
        restored = LaMetricSkyAdapter(replace(adapter.config, house_enabled=True, listed_only=True, fallback=True),
            key_file=self.key, state_directory=self.state_path, transport=self.fake, clock=self.clock,
            budget=SkyBudget(self.clock, self.clock.advance))
        self.assertTrue(restored._state.trusted)
        self.assertEqual(restored._state.data, saved)
        self.assertTrue(saved["pending"])
        self.assertIsNotNone(restored.snapshot().quarantine)

    def test_late_accepted_cancelled_reply_never_publishes_or_auto_clears(self):
        adapter = self.ready()
        self.clock.advance(1)
        self.fake.fault, self.fake.fault_operation = "late", "write-start"
        self.assertRefused("ambiguous-command", lambda: self.mutation(deadline=self.clock().mono+.3))
        context = adapter._active
        self.assertFalse(context["job"].done.is_set())
        self.assertFalse(adapter._budget._permit.acquire(blocking=False))
        self.fake.release.set()
        self.assertTrue(context["job"].done.wait(1))
        self.assertEqual(adapter.last_outcome.classification, "accepted")
        self.assertTrue(adapter.last_outcome.cancelled)
        self.assertTrue(adapter.last_outcome.late)
        self.assertTrue(adapter.observe().ambiguous)
        self.assertIsNone(adapter.read_frame()["frame"])

    def test_abort_sequence_shutdown_by_aborter_close_by_request_thread(self):
        adapter = self.ready()
        self.clock.advance(1)
        self.fake.fault, self.fake.fault_operation = "wait", "write-start"
        self.assertRefused("ambiguous-command", lambda: self.mutation(deadline=self.clock().mono+.3))
        context = adapter._active
        aborter = threading.get_ident()
        self.clock.advance(31)
        evidence = adapter._abort_context(context)
        self.assertTrue(evidence.verified)
        self.assertFalse(evidence.fallback_close)
        self.assertTrue(evidence.wrappers_closed and evidence.descriptor_closed and evidence.linger_zero)
        events = context["job"].wire.events
        self.assertIn(("shutdown-rd", aborter), events)
        self.assertIn(("close", context["job"].worker_id), events)
        self.assertNotIn(("close", aborter), events)
        self.assertLess(events.index(("shutdown-rd", aborter)), events.index(("close", context["job"].worker_id)))

    def uncertain_closed(self, *, idle_status="standby"):
        adapter = self.ready(idle_status=idle_status)
        self.fake.fault, self.fake.fault_operation = "malformed", "write-start"
        self.assertRefused("ambiguous-command", self.mutation)
        self.fake.fault = None
        self.fake.stream["status"] = idle_status
        return adapter

    def test_first_complete_post_s_observation_clears_idle_by_relaxation(self):
        for idle in ("standby", "stopped"):
            with self.subTest(idle=idle):
                adapter = self.uncertain_closed(idle_status=idle)
                count = len(self.fake.commands)
                self.clock.advance(SKY_SETTLE_SECONDS - .001)
                self.assertFalse(sky_call(adapter, 'maintenance'))
                self.assertEqual(len(self.fake.commands), count)
                self.clock.advance(.001)
                self.assertTrue(sky_call(adapter, 'maintenance'))
                self.assertFalse(adapter.observe().ambiguous)
                self.assertFalse(adapter.observe().external_sync)
                self.assertEqual(adapter._stream["status"], "stopped")
                self.assertIsNone(adapter._state.data["owned"])
                self.assertIsNone(adapter.read_frame()["frame"])
                self.assertIsNone(adapter._state.data["pending"])
                self.assertIn("cleared-by-relaxation", self.warnings)
                self.assertEqual([c.operation for c in self.fake.commands[count:]], ["read-stream", "read-display"])

    def test_unowned_receiving_stream_is_never_stopped_during_recovery(self):
        adapter = self.uncertain_closed()
        adapter._state.update(owned=None)  # confirmed prior stop, now a foreign client
        self.fake.stream["status"] = "receiving"
        self.clock.advance(5)
        count = len(self.fake.commands)
        self.assertTrue(sky_call(adapter, 'maintenance'))
        self.assertEqual(adapter.truth().state, "syncing")
        self.assertFalse(any(c.operation.startswith("write-") for c in self.fake.commands[count:]))

    def test_stale_epoch_cannot_clear_newer_quarantine(self):
        adapter = self.uncertain_closed()
        self.clock.advance(5)
        run = self.fake.run
        def raced(exchange, method, path, body, secret, pin, timeout):
            value = run(exchange, method, path, body, secret, pin, timeout)
            if path.endswith("/display"):
                adapter._quarantine()
            return value
        self.fake.run = raced
        self.assertFalse(sky_call(adapter, 'maintenance'))
        self.assertTrue(adapter.observe().ambiguous)

    def test_old_abort_callback_cannot_overwrite_a_newer_dispatch_record(self):
        adapter = self.uncertain_closed()
        old_context = adapter._active
        original = adapter._state.data["pending"]
        newer = dict(original, dispatch="f" * 32)
        adapter._state.update(pending=newer)
        adapter._quarantine()
        adapter._abort_context(old_context)
        self.assertEqual(adapter._state.data["pending"], newer)

    def test_quarantine_race_at_durable_monitor_save_cannot_retire_the_dispatch(self):
        adapter = self.uncertain_closed()
        self.clock.advance(5)
        update = adapter._state.update
        def raced(**changes):
            result = update(**changes)
            if "monitor" in changes:
                adapter._quarantine()
            return result
        adapter._state.update = raced
        self.assertFalse(sky_call(adapter, 'maintenance'))
        self.assertTrue(adapter.observe().ambiguous)
        self.assertIsNotNone(json.loads((self.state_path / "sky-state.json").read_text())["pending"])

    def test_failed_atomic_clearance_never_activates_a_tentative_monitor(self):
        adapter = self.uncertain_closed()
        self.clock.advance(5)
        update = adapter._state.update
        def raced(**changes):
            result = update(**changes)
            if "monitor" in changes:
                with adapter._lock:
                    adapter._observation_serial += 1
            return result
        adapter._state.update = raced
        self.assertFalse(sky_call(adapter, 'maintenance'))
        self.assertEqual(adapter._monitors, [])
        clock = ManualClock(mono=0)
        restored = LaMetricSkyAdapter(AdapterConfig("sky", "lametric-sky"), key_file=self.key,
                   state_directory=self.state_path, transport=self.fake, clock=clock,
                   budget=SkyBudget(clock, clock.advance))
        self.assertTrue(restored.observe().ambiguous)
        self.assertEqual(restored._monitors, [])
        adapter._state.update = update
        self.clock.advance(10)
        self.assertTrue(sky_call(adapter, 'maintenance'))
        self.assertEqual(adapter._monitors[0]["until"], self.clock().mono + 600)

    def test_relaxation_monitor_survives_restart_without_reusing_monotonic_time(self):
        adapter = self.uncertain_closed()
        self.clock.advance(5)
        self.assertTrue(sky_call(adapter, 'maintenance'))
        restarted_clock = ManualClock(mono=0)
        restored = LaMetricSkyAdapter(AdapterConfig("sky", "lametric-sky"), key_file=self.key,
                   state_directory=self.state_path, transport=self.fake, clock=restarted_clock,
                   budget=SkyBudget(restarted_clock, restarted_clock.advance))
        self.assertEqual(restored._monitors[0]["until"], 600)
        self.fake.stream["status"] = "receiving"
        sky_call(restored, 'refresh', "health")
        sky_call(restored, 'refresh', "current")
        self.assertTrue(restored.observe().ambiguous)
        self.assertEqual(restored._state.data["recovery"]["k"], 1)
        self.assertEqual(restored._recovery_after, restarted_clock().mono + 10)

    def test_suspected_late_write_requarantines_and_recovers_automatically(self):
        adapter = self.uncertain_closed()
        self.clock.advance(5)
        self.assertTrue(sky_call(adapter, 'maintenance'))
        self.fake.stream["status"] = "receiving"
        self.clock.advance(5)
        sky_call(adapter, 'refresh', "current")
        self.assertTrue(adapter.observe().ambiguous)
        self.assertEqual(adapter._state.data["recovery"]["k"], 1)
        self.assertIn("suspected-late-write", self.warnings)
        self.assertFalse(sky_call(adapter, 'maintenance'))
        self.fake.stream["status"] = "stopped"
        self.clock.advance(10)
        self.assertTrue(sky_call(adapter, 'maintenance'))
        self.assertFalse(adapter.observe().ambiguous)
        self.assertIsNone(adapter.read_frame()["frame"])

    def test_skip_preserves_health_timestamp_layout_failure_and_stays_due(self):
        adapter = self.ready()
        self.clock.advance(5)
        before = adapter.observe()
        cache = adapter._layout
        self.assertTrue(adapter._budget._permit.acquire(blocking=False))
        try:
            sky_call(adapter, 'refresh', "health")
            sky_call(adapter, 'refresh', "layout")
        finally:
            adapter._budget.release()
        self.assertTrue(adapter.observation_skipped)
        self.assertEqual(adapter.observe(), before)
        self.assertEqual(adapter._layout, cache)
        sky_call(adapter, 'refresh', "health")
        self.assertFalse(adapter.observation_skipped)

    def test_permit_wait_does_not_hold_snapshot_lock_and_stop_cancels_first(self):
        adapter = self.ready()
        self.assertTrue(adapter._budget._permit.acquire(blocking=False))
        seen = []
        def wait(seconds):
            got = adapter._lock.acquire(blocking=False)
            if got:
                adapter._lock.release()
            seen.append((got, bool(self.cancellations)))
            self.clock.advance(seconds)
        adapter._budget.sleep = wait
        try:
            self.assertRefused("deadline-exceeded", lambda: sky_call(adapter, 'set_power', False))
        finally:
            adapter._budget.release()
        self.assertTrue(seen)
        self.assertTrue(all(unlocked and cancelled for unlocked, cancelled in seen))
        self.assertEqual(adapter.last_outcome.classification, "not sent")

    def test_retry_after_limits_all_requests_and_no_upstream_word_leaks(self):
        adapter = self.ready()
        self.fake.fault, self.fake.fault_operation = "throttle", "read-device"
        adapter.invalidate("health")
        sky_call(adapter, 'refresh', "health")
        before = len(self.fake.commands)
        self.fake.fault = None
        sky_call(adapter, 'refresh', "health")
        self.assertTrue(adapter.observation_skipped)
        self.assertEqual(len(self.fake.commands), before)
        self.clock.advance(12)
        sky_call(adapter, 'refresh', "health")
        self.assertFalse(adapter.observation_skipped)


class RoundThreeTests(SkyFixture, unittest.TestCase):
    def restart(self):
        self.clock = ManualClock(wall=self.clock().wall + 1, mono=0)
        self.fake.clock = self.clock
        self.adapter = LaMetricSkyAdapter(AdapterConfig("sky", "lametric-sky"), key_file=self.key,
            state_directory=self.state_path, transport=self.fake, clock=self.clock,
            budget=SkyBudget(self.clock, self.clock.advance))
        return self.adapter

    def recover_owned(self, adapter):
        self.fake.fault = None
        adapter.invalidate("health")
        sky_call(adapter, 'refresh', "health")
        self.clock.advance(max(0, adapter._recovery_after - self.clock().mono))
        count = len(self.fake.commands)
        self.assertFalse(sky_call(adapter, 'maintenance'))  # guarded recovery stop, then S
        self.assertEqual([c.operation for c in self.fake.commands[count:]],
                         ["read-stream", "read-display", "write-stop"])
        self.assertIsNone(adapter._state.data["owned"])
        self.assertTrue(adapter.observe().ambiguous)
        self.clock.advance(max(0, adapter._recovery_after - self.clock().mono))
        self.assertTrue(sky_call(adapter, 'maintenance'))
        self.assertFalse(adapter.observe().ambiguous)
        self.assertIsNone(adapter.read_frame()["frame"])
        self.assertIsNone(adapter._session)

    def test_documented_start_reply_does_not_echo_post_process(self):
        adapter = self.ready()
        original = self.fake.run
        def documented(*args):
            reply = original(*args)
            if args[2].endswith("/start"):
                reply.body["success"]["data"]["canvas"] = {"fill_type": "scale", "render_mode": "pixel"}
            return reply
        self.fake.run = documented
        sky_call(adapter, 'apply_colours', self.frame())
        self.assertFalse(adapter.observe().ambiguous)
        self.assertEqual(len(self.fake.packets), 1)

    def test_stream_intent_and_session_are_durable_until_confirmed_stop(self):
        adapter = self.ready()
        run = self.fake.run
        records = []
        def inspect(*args):
            if args[2].endswith("/start"):
                records.append(json.loads((self.state_path / "sky-state.json").read_text()))
            return run(*args)
        self.fake.run = inspect
        sky_call(adapter, 'start_stream')
        self.assertEqual(records[0]["owned"], dict(dispatch=records[0]["pending"]["dispatch"],
                                                  session_id=None, port=None))
        state = PrivateState(self.state_path)
        self.assertEqual(state.data["owned"]["session_id"], self.fake.session)
        self.assertEqual((self.state_path / "sky-state.json").stat().st_mode & 0o777, 0o600)
        sky_call(adapter, 'stop_stream')
        self.assertIsNone(PrivateState(self.state_path).data["owned"])

    def test_restart_during_playback_recovers_only_our_stream_without_replay(self):
        adapter = self.ready()
        sky_call(adapter, 'apply_colours', self.frame())
        packets = len(self.fake.packets)
        restored = self.restart()
        self.assertTrue(restored.observe().ambiguous)
        self.recover_owned(restored)
        self.assertEqual(len(self.fake.packets), packets)
        sky_call(restored, 'refresh', "layout")
        sky_call(restored, 'apply_colours', self.frame())  # fresh intent only
        self.assertEqual(len(self.fake.packets), packets + 1)

    def test_uncertain_stop_not_applied_can_stop_our_persisted_stream(self):
        adapter = self.ready()
        sky_call(adapter, 'start_stream')
        run = self.fake.run
        def dropped(*args):
            reply = run(*args)
            if args[2].endswith("/stop"):
                self.fake.stream["status"] = "receiving"
                return Reply(200, {"success": "invalid"}, reply.fingerprint)
            return reply
        self.fake.run = dropped
        self.assertRefused("ambiguous-command", sky_method(adapter, 'stop_stream'))
        self.assertIsNotNone(PrivateState(self.state_path).data["owned"])
        self.fake.run = run
        self.recover_owned(adapter)

    def test_pre_window_stopped_observation_does_not_forget_pending_start(self):
        adapter = self.ready()
        self.fake.fault, self.fake.fault_operation = "malformed", "write-start"
        self.assertRefused("ambiguous-command", self.mutation)
        self.fake.fault = None
        self.fake.stream["status"] = "stopped"
        sky_call(adapter, 'refresh', "current")
        self.assertLess(self.clock().mono, adapter._recovery_after)
        self.assertIsNotNone(PrivateState(self.state_path).data["owned"])
        self.fake.stream["status"] = "receiving"  # delayed start after that observation
        self.recover_owned(adapter)

    def test_restart_pending_write_uses_new_process_close_origin(self):
        adapter = self.ready()
        adapter._state.update(pending=dict(target={"brightness": 10, "brightness_mode": "manual"},
                                          aborted=False, dispatch="a" * 32, watch=True))
        restored = self.restart()
        self.assertTrue(restored._state.data["pending"]["aborted"])
        self.assertEqual(restored._recovery_after, 5)
        sky_call(restored, 'refresh', "health")
        self.clock.advance(4.999)
        self.assertFalse(sky_call(restored, 'maintenance'))
        self.clock.advance(.001)
        self.assertTrue(sky_call(restored, 'maintenance'))
        self.assertIsNone(PrivateState(self.state_path).data["pending"])

    def test_due_observation_reservation_uses_ten_seconds_and_blocks_starvation(self):
        clock = ManualClock()
        budget = SkyBudget(clock, clock.advance)
        for at in (5, 6, 7.5, 9.5):
            clock.advance(at - clock().mono)
            self.assertTrue(budget.acquire(at + .3, lambda: True))
            budget.release()
        clock.advance(10.5 - clock().mono)
        self.assertFalse(budget.acquire(10.8, lambda: True))
        self.assertTrue(budget.acquire(clock().mono + 1, lambda: True, observation=True))
        budget.release()
        self.assertTrue(budget.acquire(clock().mono + 2, lambda: True))
        budget.release()

    def test_restore_and_start_share_start_spaced_deadline_on_slow_device(self):
        for latency in (.3, .6):
            with self.subTest(latency=latency):
                adapter = self.ready()
                sky_call(adapter, 'set_power', False)
                self.clock.advance(5)
                sky_call(adapter, 'refresh', "current")
                self.clock.advance(1)
                run = self.fake.run
                def slow(*args):
                    self.clock.advance(latency)
                    return run(*args)
                self.fake.run = slow
                start = self.clock().mono
                sky_call(adapter, 'apply_colours', self.frame())
                self.assertLessEqual(self.clock().mono - start, 3)
                self.assertEqual([c.operation for c in self.fake.commands][-3:],
                                 ["write-display", "read-display", "write-start"])
                self.assertIsNone(adapter._state.data["saved"])

    def test_too_little_start_budget_writes_neither_restore_nor_stream(self):
        adapter = self.ready()
        sky_call(adapter, 'set_power', False)
        before = len(self.fake.commands)
        saved = deepcopy(adapter._state.data["saved"])
        self.assertRefused("deadline-exceeded", lambda: adapter._start_stream(
            adapter._generation, self.clock().mono + 1.5))
        self.assertEqual(len(self.fake.commands), before)
        self.assertEqual(adapter._state.data["saved"], saved)

    def test_owner_brightness_change_while_off_cancels_saved_restore(self):
        adapter = self.ready()
        sky_call(adapter, 'set_power', False)
        self.fake.display.update(brightness=30, brightness_mode="auto")
        self.clock.advance(5)
        sky_call(adapter, 'refresh', "current")
        count = len(self.fake.commands)
        sky_call(adapter, 'start_stream')
        self.assertEqual(self.fake.display["brightness"], 30)
        self.assertEqual(self.fake.display["brightness_mode"], "auto")
        self.assertFalse(any(c.operation == "write-display" for c in self.fake.commands[count:]))
        self.assertEqual(self.foreign_ends, [])

    def test_limit_without_range_supports_approximate_off(self):
        adapter = self.ready()
        self.fake.display.pop("brightness_range")
        self.fake.display["brightness_limit"] = {"min": 5, "max": 100}
        sky_call(adapter, 'refresh', "current")
        self.assertTrue(adapter.capabilities().on_off)
        sky_call(adapter, 'set_power', False)
        self.assertEqual(self.fake.display["brightness"], 5)

    def test_hung_read_releases_permit_without_write_drain(self):
        adapter = self.ready()
        self.clock.advance(1)
        self.fake.fault, self.fake.fault_operation = "wait", "read-stream"
        self.assertRefused("deadline-exceeded", lambda: partial(sky_request, adapter)(
            "GET", "/api/v2/device/stream", deadline=self.clock().mono + .3))
        self.assertTrue(self.fake.entered.is_set())
        self.assertTrue(adapter._active["job"].done.is_set())
        self.assertTrue(adapter._budget._permit.acquire(blocking=False))
        adapter._budget.release()
        self.assertFalse(adapter.observe().ambiguous)
        self.fake.fault = None
        sky_call(adapter, 'set_power', False)

    def test_private_repair_flag_changes_pin_without_erasing_recovery(self):
        adapter = self.ready()
        sky_call(adapter, 'start_stream')
        recovery = PrivateState(self.state_path).data
        self.fake.fingerprint = "a" * 64
        adapter.invalidate("health")
        sky_call(adapter, 'refresh', "health")
        self.assertEqual(adapter.truth().connection["blocked"], "not-paired")
        restored = LaMetricSkyAdapter(AdapterConfig("sky", "lametric-sky"), key_file=self.key,
            state_directory=self.state_path, transport=self.fake, clock=self.clock,
            budget=SkyBudget(self.clock, self.clock.advance), reset_pin=True)
        self.assertEqual(restored._state.data["owned"], recovery["owned"])
        sky_call(restored, 'refresh', "health")
        self.assertTrue(restored.pairing_status())
        self.assertEqual(json.loads((self.state_path / "sky-pin.json").read_text())["pin"], "a" * 64)
        self.assertTrue(restored.observe().ambiguous)

    def test_bad_separate_pin_refuses_tofu_until_explicit_private_reset(self):
        self.ready()
        (self.state_path / "sky-pin.json").write_text("invalid pin record")
        adapter = self.restart()
        before = len(self.fake.commands)
        sky_call(adapter, 'refresh', "health")
        self.assertEqual(adapter.truth().connection["blocked"], "not-paired")
        self.assertEqual(len(self.fake.commands), before)
        with self.assertRaises(AdapterError):
            LaMetricSkyAdapter(AdapterConfig("sky", "lametric-sky"), key_file=self.key,
                state_directory=self.state_path, reset_pin="true")

    def test_recovery_stop_rechecks_guard_after_transport_preparation(self):
        adapter = self.ready()
        sky_call(adapter, 'start_stream')
        adapter = self.restart()
        sky_call(adapter, 'refresh', "health")
        self.clock.advance(5)
        run = self.fake.run
        def delayed(*args):
            if args[2].endswith("/stop"):
                self.clock.advance(31)  # health expires during TLS preparation
            return run(*args)
        self.fake.run = delayed
        self.assertFalse(sky_call(adapter, 'maintenance'))
        self.assertTrue(adapter.observe().ambiguous)
        self.assertEqual(self.fake.stream["status"], "receiving")
        self.assertFalse(any(c.operation == "write-stop" for c in self.fake.commands))
        self.fake.run = run
        self.recover_owned(adapter)

    def test_unknown_state_fields_cannot_be_rebuilt_even_outside_runtime(self):
        self.ready()
        current = PrivateState(self.state_path).data
        legacy = dict(version=1, pin=None, pending=None, saved=67,
                      monitor=[], recovery=dict(k=0, last_suspicion=None, epoch=0, journal=[]))
        for value, location in ((current, ()), (current, ("recovery",)), (legacy, ())):
            with self.subTest(version=value["version"], location=location):
                candidate = deepcopy(value)
                record = candidate
                for key in location:
                    record = record[key]
                # 'owned' would otherwise be overwritten by the v1 migration.
                record["owned" if value["version"] == 1 else "future_field"] = {"retain": True}
                path = self.state_path / "sky-state.json"
                path.write_bytes(json.dumps(candidate).encode())
                path.chmod(0o600)
                before = path.read_bytes()
                state = PrivateState(self.state_path)
                self.assertFalse(state.trusted)
                with self.assertRaises(AdapterError):
                    state.rebuild()
                self.assertEqual(path.read_bytes(), before)

    def test_legacy_pin_migrates_separately_and_survives_recovery_corruption(self):
        self.ready()
        (self.state_path / "sky-pin.json").rename(self.state_path / "prior-test-only-pin")
        legacy = dict(version=1, pin=self.fake.fingerprint, pending=None, saved=67,
                      monitor=[], recovery=dict(k=0, last_suspicion=None, epoch=0, journal=[]))
        path = self.state_path / "sky-state.json"
        path.write_text(json.dumps(legacy))
        path.chmod(0o600)
        restored = self.restart()
        self.assertEqual(restored._state.data["saved"], dict(brightness=67, brightness_mode="manual"))
        self.assertEqual(restored._pin.data["pin"], self.fake.fingerprint)
        path.write_text("corrupt recovery")
        restored = self.restart()
        sky_call(restored, 'refresh', "health")
        self.clock.advance(5)
        self.assertTrue(sky_call(restored, 'maintenance'))
        self.assertEqual(restored._pin.data["pin"], self.fake.fingerprint)

    def test_corrupt_state_with_foreign_stream_rebuilds_without_stopping_it(self):
        self.ready()
        path = self.state_path / "sky-state.json"
        path.write_text("corrupt recovery")
        path.chmod(0o600)
        self.fake.stream["status"] = "receiving"
        restored = self.restart()
        sky_call(restored, 'refresh', "health")
        self.clock.advance(5)
        self.assertTrue(sky_call(restored, 'maintenance'))
        self.assertFalse(restored.observe().ambiguous)
        self.assertEqual(restored.truth().state, "syncing")
        self.assertFalse(any(c.operation == "write-stop" for c in self.fake.commands))

    def test_failed_clearance_stays_quarantined_then_retries_durability(self):
        adapter = self.ready()
        adapter._state.update(pending=dict(target={"status": "stopped"}, aborted=False,
                                          dispatch="a" * 32, watch=True))
        adapter = self.restart()
        sky_call(adapter, 'refresh', "health")
        self.clock.advance(5)
        update = adapter._state.update
        def fail_retirement(**changes):
            if "pending" in changes and changes["pending"] is None:
                with patch("service.adapters.lametric_sky.os.fsync", side_effect=OSError("synthetic")):
                    return update(**changes)
            return update(**changes)
        with patch.object(adapter._state, "update", side_effect=fail_retirement):
            self.assertFalse(sky_call(adapter, 'maintenance'))
        self.assertTrue(adapter.observe().ambiguous)
        self.clock.advance(5)
        self.assertTrue(sky_call(adapter, 'maintenance'))
        self.assertFalse(adapter.observe().ambiguous)

    def test_observation_racing_retirement_keeps_a_recoverable_journal(self):
        adapter = self.ready()
        adapter._state.update(pending=dict(target={"status": "stopped"}, aborted=False,
                                          dispatch="a" * 32, watch=True))
        adapter = self.restart()
        sky_call(adapter, 'refresh', "health")
        self.clock.advance(5)
        update = adapter._state.update
        def race(**changes):
            result = update(**changes)
            if "pending" in changes and changes["pending"] is None:
                adapter._observation_serial += 1
            return result
        with patch.object(adapter._state, "update", side_effect=race):
            self.assertFalse(sky_call(adapter, 'maintenance'))
        self.assertTrue(adapter.observe().ambiguous)
        self.assertIsNotNone(PrivateState(self.state_path).data["pending"])
        self.clock.advance(5)
        self.assertTrue(sky_call(adapter, 'maintenance'))

    def test_production_transport_fence_and_eof_policy_without_socket_access(self):
        # Exercise HTTPSTransport itself. The firmware fake's duplicate permit
        # check cannot hide a missing production fence (the K8 mutant).
        self.ready()
        wire = FakeWire()
        wire.settimeout = lambda *_: None
        wire.connect = lambda *_: None
        wire.do_handshake = lambda: None
        wire.getpeercert = lambda **_: b"test-only-certificate"
        wire.makefile = lambda *_: io.BufferedReader(io.BytesIO(
            b'HTTP/1.1 200 OK\r\nContent-Length: 15\r\n\r\n{"model":"sa5"}'))
        sent = []
        wire.sendall = sent.append
        context = SimpleNamespace(options=0, wrap_socket=lambda *args, **kwargs: wire)
        with patch("service.adapters.lametric_sky.socket.socket", return_value=wire), \
             patch("service.adapters.lametric_sky.ssl.SSLContext", return_value=context):
            exchange = Exchange()
            exchange.permitted = lambda: False
            try:
                self.assertRefused("deadline-exceeded", lambda: HTTPSTransport().run(
                    exchange, "GET", "/api/v2/device", None, self.adapter._key.read(), None, 2))
            finally:
                exchange.close()
        self.assertFalse(sent)
        self.assertTrue(context.options & ssl.OP_IGNORE_UNEXPECTED_EOF)

    def test_completed_close_disables_linger_without_abort_evidence(self):
        wire = FakeWire()
        exchange = Exchange()
        exchange.attach(wire)
        exchange.close(completed=True)
        self.assertEqual(wire.linger, (0, 0))
        self.assertTrue(exchange.evidence.descriptor_closed)
        self.assertTrue(exchange.evidence.wrappers_closed)
        self.assertFalse(exchange.evidence.verified)

    def test_all_control_disk_errors_use_contract_words_and_recover_without_restart(self):
        for operation in ("start", "stop", "off"):
            with self.subTest(operation=operation):
                adapter = self.ready()
                if operation == "stop":
                    sky_call(adapter, 'start_stream')
                call = {"start": sky_method(adapter, 'start_stream'), "stop": sky_method(adapter, 'stop_stream'),
                        "off": lambda: sky_call(adapter, 'set_power', False)}[operation]
                with patch("service.adapters.lametric_sky.os.fsync", side_effect=OSError("synthetic")):
                    self.assertRefused("internal", call)
                self.assertTrue(adapter.observe().ambiguous)
                if operation == "stop":
                    self.recover_owned(adapter)
                else:
                    self.clock.advance(5)
                    self.assertTrue(sky_call(adapter, 'maintenance'))
                self.assertFalse(adapter.observe().ambiguous)


class RoundFourTests(SkyFixture, unittest.TestCase):
    def test_adapter_request_selects_graceful_completion_and_abortive_cancellation(self):
        adapter = self.ready()
        reply = partial(sky_request, adapter)("GET", "/api/v2/device")
        self.assertEqual(reply.body, {"model": "sa5"})
        job = adapter._active["job"]
        self.assertTrue(job.done.is_set())
        self.assertEqual(self.fake.wires[-1].linger, (0, 0))
        self.assertTrue(job.evidence.descriptor_closed)
        self.assertFalse(job.evidence.verified)
        self.clock.advance(1)
        self.fake.fault, self.fake.fault_operation = "wait", "read-stream"
        self.assertRefused("deadline-exceeded", lambda: partial(sky_request, adapter)(
            "GET", "/api/v2/device/stream", deadline=self.clock().mono + .3))
        job = adapter._active["job"]
        self.assertTrue(self.fake.entered.is_set())
        self.assertTrue(job.done.is_set())
        self.assertEqual(self.fake.wires[-1].linger, (1, 0))
        self.assertTrue(job.evidence.verified)
        self.assertFalse(job.evidence.fallback_close)

    def refresh_during_operation(self, adapter):
        """The writer is paused at an exact boundary until refresh returns."""
        count = len(self.fake.commands)
        completed = threading.Event()
        failures = []
        def refresh():
            try:
                adapter.invalidate("current")
                sky_call(adapter, 'refresh', "current")
            except Exception as error:
                failures.append(type(error).__name__)
            finally:
                completed.set()
        worker = threading.Thread(target=refresh, daemon=True)
        worker.start()
        self.assertTrue(completed.wait(2), "refresh must skip a busy operation")
        worker.join(1)
        self.assertFalse(failures)
        self.assertTrue(adapter.observation_skipped)
        self.assertEqual(len(self.fake.commands), count)
        self.assertNotIn("current", adapter._last_attempt)

    def test_refresh_between_saved_off_and_minimum_cannot_cancel_own_off(self):
        adapter = self.ready()
        update = adapter._state.update
        interleaved = []
        def save(**changes):
            result = update(**changes)
            if changes.get("saved") is not None:
                interleaved.append(True)
                self.refresh_during_operation(adapter)
            return result
        with patch.object(adapter._state, "update", side_effect=save):
            sky_call(adapter, 'set_power', False)
        self.assertEqual(interleaved, [True])
        self.assertEqual(self.fake.display["brightness"], 1)
        self.assertEqual(adapter._state.data["saved"]["brightness"], 67)
        self.assertFalse(self.foreign_ends)
        sky_call(adapter, 'refresh', "current")  # skipped observations remain due
        self.assertFalse(adapter.observation_skipped)
        self.assertIsNotNone(adapter._state.data["saved"])

    def test_refresh_between_restore_and_start_cannot_cancel_own_start(self):
        adapter = self.ready()
        sky_call(adapter, 'set_power', False)
        write = adapter._write_display
        interleaved = []
        def restore(*args, **kwargs):
            write(*args, **kwargs)
            self.assertEqual(self.fake.display["brightness"], 67)
            interleaved.append(True)
            self.refresh_during_operation(adapter)
        with patch.object(adapter, "_write_display", side_effect=restore):
            sky_call(adapter, 'start_stream')
        self.assertEqual(interleaved, [True])
        self.assertEqual(self.fake.stream["status"], "receiving")
        self.assertIsNone(adapter._state.data["saved"])
        self.assertIsNotNone(adapter._session)
        self.assertFalse(self.foreign_ends)
        sky_call(adapter, 'refresh', "current")
        self.assertFalse(adapter.observation_skipped)
        self.assertEqual(adapter.truth().state, "ready")

    def test_idle_foreign_stream_does_not_invent_a_playback_end(self):
        adapter = self.ready()
        self.fake.stream["status"] = "receiving"
        sky_call(adapter, 'refresh', "current")
        self.assertEqual(adapter.truth().state, "syncing")
        self.assertIsNone(adapter.last_end)
        self.assertFalse(self.foreign_ends)

    def test_owner_change_after_completed_off_preserves_user_off_end(self):
        adapter = self.ready()
        sky_call(adapter, 'apply_colours', self.frame())
        sky_call(adapter, 'set_power', False)
        adapter.last_end = {"reason": "user", "look": "off"}  # engine-owned end
        count = len(self.fake.commands)
        self.fake.display["brightness"] = 30
        sky_call(adapter, 'refresh', "current")
        self.assertIsNone(adapter._state.data["saved"])
        self.assertEqual(adapter.last_end, {"reason": "user", "look": "off"})
        self.assertFalse(self.foreign_ends)
        self.assertEqual([c.operation for c in self.fake.commands[count:]],
                         ["read-stream", "read-display"])
        self.fake.stream["status"] = "receiving"
        adapter.invalidate("current")
        sky_call(adapter, 'refresh', "current")
        self.assertEqual(adapter.last_end, {"reason": "user", "look": "off"})
        self.assertFalse(self.foreign_ends)

    def test_running_owner_change_stops_our_stream_without_quarantine_or_repair(self):
        for field, value in (("brightness", 23), ("brightness_mode", "auto")):
            with self.subTest(field=field):
                adapter = self.ready()
                sky_call(adapter, 'apply_colours', self.frame())
                count = len(self.fake.commands)
                self.fake.display[field] = value
                sky_call(adapter, 'refresh', "current")
                self.assertEqual(adapter.truth().state, "ready")
                self.assertFalse(adapter.observe().ambiguous)
                self.assertFalse(adapter._state.needs_repair)
                self.assertIsNone(adapter._state.data["pending"])
                self.assertIsNone(adapter._state.data["owned"])
                self.assertIsNone(adapter._session)
                self.assertIsNone(adapter.read_frame()["frame"])
                self.assertEqual(self.fake.stream["status"], "standby")
                self.assertEqual(self.fake.display[field], value)
                self.assertEqual([c.operation for c in self.fake.commands[count:]],
                                 ["read-stream", "read-display", "write-stop"])
                self.assertEqual(self.foreign_ends, [{"reason": "foreign", "look": "none"}])
                adapter.invalidate("current")
                sky_call(adapter, 'refresh', "current")
                self.assertEqual(len(self.foreign_ends), 1)
                sky_call(adapter, 'start_stream')
                self.assertEqual(self.fake.stream["status"], "receiving")

    def test_owner_change_ends_prepared_stream_even_without_a_frame(self):
        adapter = self.ready()
        sky_call(adapter, 'start_stream')
        self.fake.display["brightness"] = 23
        sky_call(adapter, 'refresh', "current")
        self.assertEqual(self.foreign_ends, [{"reason": "foreign", "look": "none"}])
        self.assertEqual(self.fake.stream["status"], "standby")
        self.assertEqual(adapter.truth().state, "ready")

    def test_owner_change_stop_survives_run_cancellation_and_rechecks_guard(self):
        for guard in (True, False):
            with self.subTest(guard=guard):
                adapter = self.ready()
                sky_call(adapter, 'start_stream')
                current = [True]
                adapter._is_current = lambda: current[0]
                def cancel():
                    current[0] = False  # the engine ends its run immediately
                adapter._cancel = cancel
                run = self.fake.run
                def guarded(*args):
                    if args[2].endswith("/stop") and not guard:
                        adapter._obs = replace(adapter._obs, guard_known=False)
                    return run(*args)
                self.fake.display["brightness"] = 23
                with patch.object(self.fake, "run", side_effect=guarded):
                    sky_call(adapter, 'refresh', "current")
                self.assertEqual(self.fake.stream["status"], "standby" if guard else "receiving")
                self.assertFalse(adapter.observe().ambiguous)
                self.assertFalse(adapter._state.needs_repair)
                self.assertEqual(self.foreign_ends, [{"reason": "foreign", "look": "none"}])
                if guard:
                    self.assertIsNone(adapter._session)
                    self.assertIsNone(adapter._state.data["owned"])

    def test_not_sent_owner_stop_can_retry_without_repeating_the_end(self):
        adapter = self.ready()
        sky_call(adapter, 'start_stream')
        self.fake.display["brightness"] = 23
        self.fake.fault, self.fake.fault_operation = "before-send", "write-stop"
        sky_call(adapter, 'refresh', "current")
        self.assertFalse(adapter.observe().ambiguous)
        self.assertFalse(adapter._state.needs_repair)
        self.assertEqual(self.foreign_ends, [{"reason": "foreign", "look": "none"}])
        self.fake.fault = None
        adapter.invalidate("current")
        sky_call(adapter, 'refresh', "current")
        self.assertEqual(self.fake.stream["status"], "standby")
        self.assertEqual(self.foreign_ends, [{"reason": "foreign", "look": "none"}])

    def test_uncertain_stop_after_owner_change_still_quarantines_without_disk_repair(self):
        adapter = self.ready()
        sky_call(adapter, 'start_stream')
        self.fake.display["brightness"] = 23
        self.fake.fault, self.fake.fault_operation = "after-send", "write-stop"
        sky_call(adapter, 'refresh', "current")
        self.assertTrue(adapter.observe().ambiguous)
        self.assertFalse(adapter._state.needs_repair)
        self.assertIsNotNone(adapter._state.data["pending"])
        self.assertEqual(self.foreign_ends, [{"reason": "foreign", "look": "none"}])

    def test_auto_restore_accepts_ambient_adjusted_brightness_readback(self):
        adapter = self.ready()
        self.fake.display["brightness_mode"] = "auto"
        sky_call(adapter, 'refresh', "current")
        sky_call(adapter, 'set_power', False)
        run = self.fake.run
        def ambient(*args):
            reply = run(*args)
            if args[1:3] == ("GET", "/api/v2/device/display") and reply.body["brightness_mode"] == "auto":
                reply.body["brightness"] = 23
            return reply
        with patch.object(self.fake, "run", side_effect=ambient):
            sky_call(adapter, 'start_stream')
            self.assertEqual(adapter._display["brightness"], 23)
        self.assertEqual(self.fake.display["brightness_mode"], "auto")
        self.assertTrue(adapter.capabilities().on_off)
        self.assertIsNone(adapter._state.data["saved"])
        self.assertEqual(adapter.truth().state, "ready")

    def test_auto_run_ignores_ambient_value_but_detects_a_mode_change(self):
        adapter = self.ready()
        self.fake.display["brightness_mode"] = "auto"
        sky_call(adapter, 'refresh', "current")
        sky_call(adapter, 'start_stream')
        self.fake.display["brightness"] = 23
        adapter.invalidate("current")
        sky_call(adapter, 'refresh', "current")
        self.assertEqual(self.fake.stream["status"], "receiving")
        self.assertEqual(adapter.truth().state, "ready")
        self.assertFalse(self.foreign_ends)
        self.fake.display["brightness_mode"] = "manual"
        adapter.invalidate("current")
        sky_call(adapter, 'refresh', "current")
        self.assertEqual(self.fake.stream["status"], "standby")
        self.assertEqual(self.foreign_ends, [{"reason": "foreign", "look": "none"}])

    def construct_with_reset(self, reset):
        return LaMetricSkyAdapter(AdapterConfig("sky", "lametric-sky"), key_file=self.key,
            state_directory=self.state_path, transport=self.fake, clock=self.clock,
            budget=SkyBudget(self.clock, self.clock.advance), reset_pin=reset)

    def test_reset_pin_left_true_is_consumed_once_across_restarts(self):
        self.ready()
        self.fake.fingerprint = "a" * 64
        adapter = self.construct_with_reset(True)
        sky_call(adapter, 'refresh', "health")
        self.assertTrue(adapter.pairing_status())
        self.fake.fingerprint = "b" * 64
        adapter = self.construct_with_reset(True)
        count = len(self.fake.commands)
        sky_call(adapter, 'refresh', "health")
        self.assertEqual(adapter.truth().connection["blocked"], "not-paired")
        self.assertEqual(len(self.fake.commands), count)
        self.assertEqual(json.loads((self.state_path / "sky-pin.json").read_text())["pin"], "a" * 64)
        self.construct_with_reset(False)  # explicit disarm permits a later private reset
        adapter = self.construct_with_reset(True)
        sky_call(adapter, 'refresh', "health")
        self.assertTrue(adapter.pairing_status())

    def test_reset_pin_consumption_survives_failed_health_and_legacy_pin_loads(self):
        self.ready()
        pin_path = self.state_path / "sky-pin.json"
        legacy = json.loads(pin_path.read_text())
        legacy.pop("reset_consumed", None)
        pin_path.write_text(json.dumps(legacy))
        self.assertEqual(self.construct_with_reset(False)._pin.data["pin"], self.fake.fingerprint)
        self.fake.model = "sa8"
        adapter = self.construct_with_reset(True)
        sky_call(adapter, 'refresh', "health")
        self.assertFalse(adapter.pairing_status())
        self.assertIsNone(adapter._pin.data["pin"])
        self.fake.model = "sa5"
        self.fake.fingerprint = "a" * 64
        adapter = self.construct_with_reset(True)
        sky_call(adapter, 'refresh', "health")
        self.assertTrue(adapter.pairing_status())
        self.fake.fingerprint = "b" * 64
        adapter = self.construct_with_reset(True)
        sky_call(adapter, 'refresh', "health")
        self.assertEqual(adapter.truth().connection["blocked"], "not-paired")

    def test_hung_tcp_connect_uses_request_budget_and_releases_permit(self):
        for method, path in (("GET", "/api/v2/device"), ("PUT", "/api/v2/device/display")):
            with self.subTest(method=method):
                adapter = self.ready()
                self.clock.advance(1)
                release = threading.Event()
                wires = []
                class ConnectingWire(FakeWire):
                    def __init__(self, *args):
                        super().__init__()
                        wires.append(self)
                    def settimeout(self, timeout):
                        self.timeout = timeout
                    def connect(self, address):
                        # Like an OS connect timeout: SHUT_RD/close does not
                        # complete this wait; only its own timeout can do so.
                        release.wait(self.timeout)
                        raise TimeoutError()
                body = {"brightness": 1, "brightness_mode": "manual"} if method == "PUT" else None
                adapter._transport = HTTPSTransport()
                try:
                    with patch("service.adapters.lametric_sky.socket.socket", ConnectingWire):
                        with self.assertRaises(AdapterError):
                            partial(sky_request, adapter)(method, path, body, target=body,
                                             deadline=self.clock().mono + .35)
                        context = adapter._active
                        self.assertTrue(context["job"].done.is_set())
                        self.assertFalse(context["late"])
                        self.assertLessEqual(wires[0].timeout, .35)
                        self.assertTrue(adapter._budget._permit.acquire(blocking=False))
                        adapter._budget.release()
                        self.assertFalse(context["job"].transmitted)
                        self.assertTrue(wires[0].closed)
                        self.assertFalse(adapter.observe().ambiguous)
                        self.assertIsNone(adapter._state.data["pending"])
                finally:
                    release.set()
                    self.assertTrue(adapter._active["job"].done.wait(2))


class RoundSixTests(SkyFixture, unittest.TestCase):
    def test_default_look_owner_changes_preserve_the_recorded_user_end(self):
        for change in ("brightness", "external-stop"):
            with self.subTest(change=change):
                adapter = self.ready()
                sky_call(adapter, 'apply_colours', self.frame())
                self.clock.advance(1)
                sky_call(adapter, 'set_power', True, colour={"hue": 30, "sat": 100})
                adapter.last_end = {"reason": "user", "look": "default"}
                count = len(self.fake.commands)
                if change == "brightness":
                    self.fake.display["brightness"] = 23
                else:
                    self.fake.stream["status"] = "standby"
                sky_call(adapter, 'refresh', "current")
                self.assertEqual(adapter.last_end, {"reason": "user", "look": "default"})
                self.assertFalse(self.foreign_ends)
                self.assertEqual(self.fake.stream["status"], "standby")
                self.assertFalse(adapter.observe().ambiguous)
                expected = ["read-stream", "read-display"]
                if change == "brightness":
                    expected.append("write-stop")
                self.assertEqual([c.operation for c in self.fake.commands[count:]], expected)

    def test_idle_default_look_suspicion_keeps_user_end_and_recovery_notification_order(self):
        adapter = self.ready()
        RecoveryTests.cleared_display(self, 10)
        sky_call(adapter, 'set_power', True)
        adapter.last_end = {"reason": "user", "look": "default"}
        notifications = []
        def notified(name):
            self.assertFalse(adapter._operation.locked(), name)
            notifications.append(name)
        adapter._cancel = lambda: notified("cancel")
        adapter._end_foreign = lambda end: notified("end")
        adapter._warn = lambda code: notified(code)
        adapter._recovery_log = lambda entry: notified(entry["code"] + "-log")
        self.fake.display["brightness"] = 10
        sky_call(adapter, 'refresh', "current")
        self.assertTrue(adapter.observe().ambiguous)
        self.assertEqual(adapter.last_end, {"reason": "user", "look": "default"})
        self.assertEqual(notifications, ["cancel", "suspected-late-write", "suspected-late-write-log"])

    def test_start_reusing_default_session_is_a_run_before_its_first_frame(self):
        adapter = self.ready()
        sky_call(adapter, 'set_power', True)
        adapter.last_end = {"reason": "user", "look": "default"}
        count = len(self.fake.commands)
        sky_call(adapter, 'start_stream')
        self.assertEqual(len(self.fake.commands), count)  # reuse the owned session
        self.assertIsNone(adapter.read_frame()["frame"])
        self.fake.stream["status"] = "stopped"
        sky_call(adapter, 'refresh', "current")
        self.assertEqual(self.foreign_ends, [{"reason": "foreign", "look": "none"}])

    def test_refused_stop_still_ends_the_run_while_its_stream_session_remains(self):
        adapter = self.ready()
        sky_call(adapter, 'start_stream')
        self.fake.fault, self.fake.fault_operation = "before-send", "write-stop"
        self.assertRefused("device-unreachable", sky_method(adapter, 'stop_stream'))
        self.assertIsNotNone(adapter._session)
        adapter.last_end = {"reason": "user", "look": "none"}
        self.fake.fault = None
        self.fake.stream["status"] = "stopped"
        sky_call(adapter, 'refresh', "current")
        self.assertEqual(adapter.last_end, {"reason": "user", "look": "none"})
        self.assertFalse(self.foreign_ends)

    def test_foreign_end_callback_can_stop_synchronously_with_notifications_in_order(self):
        adapter = self.ready()
        sky_call(adapter, 'start_stream')
        notifications, stopped = [], []
        def notified(name):
            self.assertFalse(adapter._operation.locked(), name)
            notifications.append(name)
        def end(last_end):
            notified("end")
            self.assertEqual(last_end, {"reason": "foreign", "look": "none"})
            sky_call(adapter, 'stop_stream')
            stopped.append(True)
        adapter._cancel = lambda: notified("cancel")
        adapter._end_foreign = end
        adapter._warn = lambda code: notified(code)
        self.fake.stream["status"] = "stopped"
        sky_call(adapter, 'refresh', "current")
        self.assertEqual(stopped, [True])
        self.assertEqual(notifications, ["cancel", "end", "ownership-lost", "cancel"])

    def test_stop_interrupts_running_refresh_and_takes_the_next_http_permit(self):
        for action in ("stop_stream", "off", "default"):
            with self.subTest(action=action):
                adapter = self.ready()
                sky_call(adapter, 'apply_colours', self.frame())
                self.clock.advance(1)
                generation = adapter.capture_intent()
                count = len(self.fake.commands)
                self.fake.fault, self.fake.fault_operation = "wait", "read-stream"
                failures, finished = [], threading.Event()
                def refresh():
                    try:
                        sky_call(adapter, 'refresh', "current")
                    except Exception as error:
                        failures.append(error)
                reader = threading.Thread(target=refresh, daemon=True)
                reader.start()
                self.assertTrue(self.fake.entered.wait(2))
                job, wire = adapter._active["job"], self.fake.wires[-1]
                def stop():
                    try:
                        if action == "stop_stream":
                            sky_call(adapter, 'stop_stream')
                        else:
                            sky_call(adapter, 'set_power', action == "default")
                    except Exception as error:
                        failures.append(error)
                    finally:
                        finished.set()
                stopper = threading.Thread(target=stop, daemon=True)
                stopper.start()
                try:
                    self.assertTrue(wire.woken.wait(2), "Stop must interrupt the active read")
                    self.assertNotEqual(adapter.capture_intent(), generation)
                    self.assertIsNone(adapter.read_frame()["frame"])
                    self.assertTrue(finished.wait(2), "Stop must not wait for the read deadline")
                finally:
                    self.fake.release.set()
                    reader.join(4)
                    stopper.join(4)
                self.assertFalse(reader.is_alive())
                self.assertFalse(stopper.is_alive())
                self.assertFalse(failures)
                self.assertTrue(job.done.is_set())
                operations = [c.operation for c in self.fake.commands[count:]]
                expected = {"stop_stream": ["read-stream", "write-stop"],
                            "off": ["read-stream", "write-stop", "write-display", "read-display"],
                            "default": ["read-stream"]}[action]
                self.assertEqual(operations, expected)
                self.assertFalse(adapter.observe().ambiguous)
                self.assertFalse(self.foreign_ends)

    def test_pending_stop_prevents_a_new_refresh_from_taking_its_permit(self):
        adapter = self.ready()
        sky_call(adapter, 'start_stream')
        self.fake.fault, self.fake.fault_operation = "wait", "read-stream"
        reader = threading.Thread(target=lambda: sky_call(adapter, 'refresh', "current"), daemon=True)
        reader.start()
        self.assertTrue(self.fake.entered.wait(2))
        job = adapter._active["job"]
        interrupted, release = threading.Event(), threading.Event()
        failures = []
        abort = job.abort
        def paused_abort():
            result = abort()
            interrupted.set()
            if not release.wait(2):
                raise AssertionError("Stop barrier timed out")
            return result
        def stop():
            try:
                sky_call(adapter, 'stop_stream')
            except Exception as error:
                failures.append(error)
        with patch.object(job, "abort", side_effect=paused_abort):
            stopper = threading.Thread(target=stop, daemon=True)
            stopper.start()
            try:
                self.assertTrue(interrupted.wait(2))
                reader.join(2)
                self.assertFalse(reader.is_alive())
                self.assertFalse(adapter._operation.locked())
                count = len(self.fake.commands)
                sky_call(adapter, 'refresh', "current")
                self.assertTrue(adapter.observation_skipped)
                self.assertEqual(len(self.fake.commands), count)
                self.assertNotIn("current", adapter._last_attempt)
            finally:
                release.set()
                self.fake.release.set()
                reader.join(4)
                stopper.join(4)
        self.assertFalse(stopper.is_alive())
        self.assertFalse(failures)
        self.assertEqual(self.fake.commands[-1].operation, "write-stop")


class RoundSevenTests(SkyFixture, unittest.TestCase):
    def overlapping_looks(self, first, second_on, *, readback, stale_body=None):
        adapter = self.ready()
        if first == "start":
            sky_call(adapter, 'set_power', False)
        else:
            sky_call(adapter, 'apply_colours', self.frame())
        self.clock.advance(5)
        sky_call(adapter, 'refresh', "current")
        self.clock.advance(1)
        original_display = 67
        entered, release, stop_waiting = (threading.Event() for _ in range(3))
        outcomes = {}
        run, acquire = self.fake.run, adapter._operation.acquire

        def held_reply(exchange, method, path, *args):
            reply = run(exchange, method, path, *args)
            if (path.endswith("/display") and method == ("GET" if readback else "PUT")
                    and not entered.is_set()):
                entered.set()
                if not release.wait(4):
                    raise AssertionError("display reply barrier timed out")
                if exchange.aborted:
                    raise OSError("synthetic aborted readback")
                if stale_body is not None:
                    reply = replace(reply, body=stale_body)
            return reply

        def queued(*args, **kwargs):
            if kwargs.get("priority"):
                stop_waiting.set()
            return acquire(*args, **kwargs)

        def invoke(name, action):
            try:
                action()
                outcomes[name] = "ok"
            except AdapterError as error:
                outcomes[name] = error.word
            except Exception as error:
                outcomes[name] = type(error).__name__

        first_action = sky_method(adapter, 'start_stream') if first == "start" else lambda: sky_call(adapter, 'set_power', False)
        leader = threading.Thread(target=lambda: invoke("first", first_action), daemon=True)
        follower = threading.Thread(target=lambda: invoke("second", lambda: sky_call(adapter, 'set_power', second_on)),
                                    daemon=True)
        with patch.object(self.fake, "run", side_effect=held_reply):
            leader.start()
            try:
                self.assertTrue(entered.wait(2), "first sequence did not reach its display reply")
                job = adapter._active["job"]
                generation = adapter.capture_intent()
                with patch.object(job, "abort", wraps=job.abort) as abort:
                    with patch.object(adapter._operation, "acquire", side_effect=queued):
                        follower.start()
                        try:
                            self.assertTrue(stop_waiting.wait(2), "Stop did not reach operation acquisition")
                            self.assertNotEqual(adapter.capture_intent(), generation)
                            self.assertIsNone(adapter.read_frame()["frame"])
                            self.assertTrue(adapter.capabilities().on_off)
                            abort.assert_not_called()
                        finally:
                            release.set()
                            leader.join(4)
                            follower.join(4)
            finally:
                release.set()
                leader.join(4)
                if follower.ident is not None:
                    follower.join(4)
        self.assertFalse(leader.is_alive())
        self.assertFalse(follower.is_alive())
        self.assertEqual(outcomes, {"first": "deadline-exceeded", "second": "ok"})
        self.assertTrue(adapter.capabilities().on_off)
        self.assertFalse(adapter.observe().ambiguous)
        self.assertEqual(self.fake.display["brightness"], original_display if second_on else 1)
        self.assertEqual(self.fake.stream["status"], "receiving" if second_on else "standby")

    def test_p26_stop_during_start_restore_or_off_readback(self):
        for first, second_on in (("start", False), ("off", True)):
            with self.subTest(first=first, second_on=second_on):
                self.overlapping_looks(first, second_on, readback=True)

    def test_p27_stop_during_prior_minimum_put_completion(self):
        for second_on in (False, True):
            with self.subTest(second_on=second_on):
                self.overlapping_looks("off", second_on, readback=False)

    def test_superseded_malformed_or_mismatching_readback_cannot_disable_the_new_look(self):
        for body in ([], {"brightness": 45, "brightness_mode": "manual",
                          "brightness_range": {"min": 1, "max": 100}}):
            with self.subTest(body=body):
                self.overlapping_looks("off", True, readback=True, stale_body=body)

    def test_set_power_rechecks_display_after_operation_acquisition(self):
        for on in (False, True):
            with self.subTest(on=on):
                adapter = self.ready()
                acquire = adapter._operation.acquire
                count = len(self.fake.commands)
                def invalidated(*args, **kwargs):
                    acquired = acquire(*args, **kwargs)
                    with adapter._lock:
                        adapter._display = None
                    return acquired
                with patch.object(adapter._operation, "acquire", side_effect=invalidated):
                    self.assertRefused("unsupported", lambda: sky_call(adapter, 'set_power', on))
                self.assertEqual(len(self.fake.commands), count)
                self.assertFalse(adapter._operation.locked())

    def test_off_saves_the_display_observed_after_acquiring_the_operation(self):
        adapter = self.ready()
        acquire = adapter._operation.acquire
        def changed(*args, **kwargs):
            acquired = acquire(*args, **kwargs)
            with adapter._lock:
                adapter._display = dict(adapter._display, brightness=45, minimum=2)
            return acquired
        with patch.object(adapter._operation, "acquire", side_effect=changed):
            sky_call(adapter, 'set_power', False)
        self.assertEqual(adapter._state.data["saved"], {"brightness": 45, "brightness_mode": "manual"})
        self.assertEqual(self.fake.display["brightness"], 2)

    def test_failed_display_readbacks_preserve_the_supported_display_cache(self):
        for fault in ("before-send", "after-send", "throttle", "redirect"):
            with self.subTest(fault=fault):
                adapter = self.ready()
                display = deepcopy(adapter._display)
                self.fake.fault, self.fake.fault_operation = fault, "read-display"
                self.assertRefused("device-unreachable", lambda: sky_call(adapter, 'set_power', False))
                self.assertEqual(adapter._display, display)
                self.assertTrue(adapter.capabilities().on_off)
                self.assertFalse(adapter.observe().ambiguous)

    def test_malformed_display_readbacks_disable_approximate_off(self):
        for body in ({"brightness": "unverifiable"}, [], None):
            with self.subTest(body=body):
                adapter = self.ready()
                run = self.fake.run
                def malformed(exchange, method, path, *args):
                    reply = run(exchange, method, path, *args)
                    return replace(reply, body=body) if method == "GET" and path.endswith("/display") else reply
                with patch.object(self.fake, "run", side_effect=malformed):
                    self.assertRefused("unsupported", lambda: sky_call(adapter, 'set_power', False))
                self.assertIsNone(adapter._display)
                self.assertFalse(adapter.capabilities().on_off)

    def test_cancelled_and_failed_transport_readbacks_cannot_invalidate_display_support(self):
        for word in ("deadline-exceeded", "unsupported"):
            with self.subTest(word=word):
                adapter = self.ready()
                display, run = deepcopy(adapter._display), self.fake.run
                def failed(exchange, method, path, *args):
                    if method == "GET" and path.endswith("/display"):
                        raise AdapterError(word)
                    return run(exchange, method, path, *args)
                with patch.object(self.fake, "run", side_effect=failed):
                    self.assertRefused(word, lambda: sky_call(adapter, 'set_power', False))
                self.assertEqual(adapter._display, display)
                self.assertTrue(adapter.capabilities().on_off)

    def test_mutators_map_unexpected_exceptions_to_contract_words(self):
        for operation in ("start", "stop", "off", "default", "colours", "effect"):
            with self.subTest(operation=operation):
                adapter = self.ready()
                action = {"start": sky_method(adapter, 'start_stream'), "stop": sky_method(adapter, 'stop_stream'),
                          "off": lambda: sky_call(adapter, 'set_power', False), "default": lambda: sky_call(adapter, 'set_power', True),
                          "colours": lambda: sky_call(adapter, 'apply_colours', self.frame()),
                          "effect": lambda: sky_call(adapter, 'play_effect', "unsupported", PlaySettings())}[operation]
                with patch.object(adapter, "_allow", side_effect=TypeError("synthetic private detail")):
                    self.assertRefused("internal", action)
                self.assertEqual(adapter.last_outcome.error, "internal")

    def test_raw_recovery_failure_also_stays_inside_the_control_contract(self):
        adapter = self.ready()
        with patch.object(adapter, "_allow", side_effect=AdapterError("persistence-failed")):
            with patch.object(adapter, "_storage_recovery", side_effect=OSError("synthetic private detail")):
                self.assertRefused("internal", lambda: sky_call(adapter, 'set_power', False))
        self.assertEqual(adapter.last_outcome.error, "internal")

    def test_pending_stop_alone_blocks_ordinary_operation_admission(self):
        adapter = self.ready()
        operation = adapter._operation
        # Pin operation priority independently of the GET fences: no request
        # is involved, and neither a poll nor an ordinary writer may enter.
        with operation.prioritise_stop():
            for options in ({"blocking": False}, {"timeout": 0}):
                acquired = operation.acquire(**options)
                if acquired:
                    operation.release()
                self.assertFalse(acquired)
            self.assertTrue(operation.acquire(blocking=False, priority=True))
            operation.release()
        self.assertTrue(operation.acquire(blocking=False))
        operation.release()

    def test_pending_stop_fences_a_read_inside_an_already_admitted_observation(self):
        for recovery in (False, True):
            with self.subTest(recovery=recovery):
                adapter = self.ready()
                active, count = adapter._active, len(self.fake.commands)
                self.assertTrue(adapter._operation.acquire(blocking=False))
                try:
                    # The observation already owns the operation. Keep its
                    # generation/epoch current to isolate the pending-Stop fence.
                    with adapter._operation.prioritise_stop():
                        self.assertRefused("deadline-exceeded", lambda: partial(sky_request, adapter)(
                            "GET", "/api/v2/device/stream", recovery=recovery, observation=True,
                            generation=adapter._epoch if recovery else adapter._generation))
                finally:
                    adapter._operation.release()
                self.assertIs(adapter._active, active)
                self.assertEqual(len(self.fake.commands), count)

    def test_stop_between_first_get_check_and_active_publication_refuses_dispatch(self):
        adapter = self.ready()
        entered, release, stop_waiting = (threading.Event() for _ in range(3))
        active = adapter._active
        failures = []
        acquire = adapter._operation.acquire

        class PausedPin(dict):
            def __getitem__(self, key):
                value = super().__getitem__(key)
                if key == "pin":
                    entered.set()
                    if not release.wait(4):
                        raise AssertionError("pre-publication barrier timed out")
                return value

        def queued(*args, **kwargs):
            if kwargs.get("priority"):
                stop_waiting.set()
            return acquire(*args, **kwargs)

        def observe():
            try:
                self.assertTrue(adapter._operation.acquire(blocking=False))
                try:
                    self.assertRefused("deadline-exceeded", lambda: partial(sky_request, adapter)(
                        "GET", "/api/v2/device/stream", observation=True))
                finally:
                    adapter._operation.release()
            except Exception as error:
                failures.append(error)

        def stop():
            try:
                sky_call(adapter, 'stop_stream')
            except Exception as error:
                failures.append(error)

        reader, stopper = (threading.Thread(target=action, daemon=True) for action in (observe, stop))
        with patch.object(adapter._pin, "data", PausedPin(adapter._pin.data)):
            with patch.object(adapter._operation, "acquire", side_effect=queued):
                with patch.object(self.fake, "run", wraps=self.fake.run) as dispatch:
                    reader.start()
                    try:
                        self.assertTrue(entered.wait(2))
                        stopper.start()
                        self.assertTrue(stop_waiting.wait(2))
                        self.assertIs(adapter._active, active)  # Stop saw no in-flight GET to abort.
                    finally:
                        release.set()
                        reader.join(4)
                        if stopper.ident is not None:
                            stopper.join(4)
                    dispatch.assert_not_called()  # Even a zero-byte request worker must not be admitted.
        self.assertFalse(reader.is_alive())
        self.assertFalse(stopper.is_alive())
        self.assertFalse(failures)
        self.assertIs(adapter._active, active)


class RoundFiveTests(ErrorAssertions, unittest.TestCase):
    def test_abort_cannot_win_between_final_check_and_socket_write(self):
        exchange = Exchange()
        writes_after_abort = []
        class AbortAtUnlock:
            def __init__(self):
                self.mutex = threading.Lock()
                self.fired = False
            def __enter__(self):
                self.mutex.acquire()
            def __exit__(self, *args):
                abort = exchange.transmitted and not self.fired
                self.fired |= abort
                self.mutex.release()
                if abort:
                    # Deterministically give abort the first turn after the
                    # final permit-check critical section releases its mutex.
                    exchange.abort()
        exchange.lock = AbortAtUnlock()
        class Wire(FakeWire):
            def __init__(self, *args):
                super().__init__()
            def settimeout(self, value):
                self.timeout = value
            def connect(self, address):
                pass
            def do_handshake(self):
                pass
            def getpeercert(self, **kwargs):
                return b"synthetic certificate"
            def send(self, data):
                writes_after_abort.append(exchange.aborted)
                return len(data)
            def sendall(self, data):
                self.send(data)
            def makefile(self, mode):
                return io.BufferedReader(io.BytesIO(
                    b'HTTP/1.1 200 OK\r\nContent-Length: 15\r\n\r\n{"model":"sa5"}'))
        context = SimpleNamespace(options=0, wrap_socket=lambda raw, **kwargs: raw)
        secret = SimpleNamespace(authorization=lambda: b"Basic synthetic")
        with patch("service.adapters.lametric_sky.socket.socket", Wire), \
             patch("service.adapters.lametric_sky.ssl.SSLContext", return_value=context), \
             patch.object(exchange.done, "wait", return_value=True):
            try:
                HTTPSTransport().run(exchange, "GET", "/api/v2/device", None, secret, None, 2)
            finally:
                exchange.close(completed=True)
        self.assertTrue(exchange.lock.fired)
        self.assertEqual(writes_after_abort, [False])
        self.assertTrue(exchange.evidence.verified)

    def test_abort_wins_over_completed_reply_when_read_wakes_as_eof(self):
        exchange = Exchange()
        wire = FakeWire()
        exchange.attach(wire)
        # Linux SHUT_RD can make a pending read return EOF instead of raising.
        # Even a transport returning a reply after that wake cannot undo abort.
        with patch.object(exchange.done, "wait", return_value=True):
            exchange.abort()
        exchange.close(completed=True)
        self.assertEqual(wire.linger, (1, 0))
        self.assertTrue(exchange.evidence.verified)
        self.assertFalse(exchange.evidence.fallback_close)

    def test_partial_write_rechecks_permit_before_sending_remainder(self):
        exchange = Exchange()
        permitted = [True]
        exchange.permitted = lambda: permitted[0]
        sent = []
        def send(data):
            sent.append(bytes(data[:1]))
            permitted[0] = False
            return 1
        wire = SimpleNamespace(settimeout=lambda _: None, send=send)
        self.assertRefused("deadline-exceeded", lambda: HTTPSTransport._send_request(
            exchange, wire, b"GET / HTTP/1.1\r\nAuthorization: synthetic\r\n\r\n", 2))
        self.assertEqual(sent, [b"G"])

    def test_abort_and_permit_loss_stop_nonblocking_tls_retries(self):
        for error in (ssl.SSLWantReadError, ssl.SSLWantWriteError):
            for abort in (False, True):
                with self.subTest(error=error, abort=abort):
                    exchange = Exchange()
                    wire = FakeWire()
                    wire.settimeout = lambda _: None
                    exchange.attach(wire)
                    permitted = [True]
                    exchange.permitted = lambda: permitted[0]
                    waiting = threading.Event()
                    release = threading.Event()
                    attempts, outcomes, failures = [], [], []
                    def send(data):
                        attempts.append(True)
                        raise error()
                    wire.send = send
                    def ready(readers, writers, errors, timeout):
                        # The wait must release the mutex so abort can win.
                        waiting.set()
                        if not (wire.woken if abort else release).wait(2):
                            raise AssertionError("writer did not wake")
                        return readers, writers, []
                    def request():
                        exchange.worker_id = threading.get_ident()
                        try:
                            HTTPSTransport._send_request(exchange, wire, b"synthetic request", 33)
                        except AdapterError as refused:
                            outcomes.append(refused.word)
                        except Exception as failure:
                            failures.append(type(failure).__name__)
                        finally:
                            exchange.close()
                            exchange.done.set()
                    worker = threading.Thread(target=request, daemon=True)
                    with patch("service.adapters.lametric_sky.select.select", side_effect=ready):
                        worker.start()
                        try:
                            self.assertTrue(waiting.wait(2))
                            if abort:
                                evidence = exchange.abort()
                                self.assertTrue(evidence.verified)
                                self.assertFalse(evidence.fallback_close)
                            else:
                                permitted[0] = False
                                release.set()
                            self.assertTrue(exchange.done.wait(2))
                        finally:
                            release.set()
                            wire.woken.set()
                            worker.join(2)
                    self.assertFalse(worker.is_alive())
                    self.assertFalse(failures)
                    self.assertEqual(outcomes, ["deadline-exceeded"])
                    self.assertEqual(attempts, [True])


class RealLoopbackTests(SkyFixture, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
        except OSError as error:
            if (error.errno == errno.EPERM and os.environ.get("CI") != "true"
                    and os.environ.get("SKY_REQUIRE_LOOPBACK") != "1"):
                raise unittest.SkipTest("sandbox denies loopback bind (EPERM); real SKY TLS/UDP not run")
            raise

    def server(self, handler):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(3)
        self.addCleanup(listener.close)
        fixture = Path(__file__).parent / "fixtures" / "lametric-sky-test-only"
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(fixture / "cert.pem", fixture / "server-key.pem")
        completed = threading.Event()
        failures = []
        def serve():
            try:
                raw, _ = listener.accept()
                with context.wrap_socket(raw, server_side=True) as wire:
                    wire.settimeout(3)
                    handler(wire)
            except Exception as error:
                failures.append(type(error).__name__)  # no raw exception material
            finally:
                completed.set()
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        self.addCleanup(lambda: thread.join(4))
        return HTTPSTransport("127.0.0.1", port=listener.getsockname()[1]), completed, failures

    def secret(self):
        temporary = tempfile.TemporaryDirectory(prefix="sky-key-test-only-")
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name) / "key-test-only"
        path.write_bytes(b"PUBLIC-SYNTHETIC-TEST-KEY")
        path.chmod(0o600)
        return OwnerKeyFile(path).read()

    def raw_tls_server(self, handler, version, *, expect_request=True):
        """MemoryBIO TLS: inspect TCP bytes after handshake or complete request.

        SSLSocket.recv can hide TLS alerts/EOF; it cannot prove RST-only.
        """
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(3)
        self.addCleanup(listener.close)
        fixture = Path(__file__).parent / "fixtures" / "lametric-sky-test-only"
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(fixture / "cert.pem", fixture / "server-key.pem")
        context.minimum_version = context.maximum_version = version
        if not expect_request:
            # A refused client may reset before TLS 1.3 session tickets flush.
            # Keep the peer read-only after handshake so that write-side
            # BrokenPipe cannot consume the reset before raw recv observes it.
            context.num_tickets = 0
        completed, request_read = threading.Event(), threading.Event()
        failures, peer = [], []
        def serve():
            try:
                raw, _ = listener.accept()
                with raw:
                    raw.settimeout(3)
                    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
                    tls = context.wrap_bio(incoming, outgoing, server_side=True)
                    def flush():
                        data = outgoing.read()
                        if data:
                            raw.sendall(data)
                    while True:
                        try:
                            tls.do_handshake()
                            flush()
                            break
                        except ssl.SSLWantReadError:
                            flush()
                            incoming.write(raw.recv(65536))
                    request = b""
                    if not expect_request and (tls.pending() or incoming.pending):
                        raise AssertionError("unexpected client bytes after handshake")
                    while expect_request:
                        try:
                            request += tls.read(65536)
                            if b"\r\n\r\n" in request:
                                headers, body = request.split(b"\r\n\r\n", 1)
                                length = next(int(line.split(b":", 1)[1]) for line in headers.split(b"\r\n")
                                              if line.lower().startswith(b"content-length:"))
                                if len(body) == length:
                                    break
                        except ssl.SSLWantReadError:
                            flush()
                            incoming.write(raw.recv(65536))
                    flush()
                    handler(tls, flush)
                    request_read.set()
                    post = b""
                    try:
                        while True:
                            data = raw.recv(65536)
                            if not data:
                                peer.append(("FIN", post))
                                break
                            post += data
                    except ConnectionResetError:
                        peer.append(("RST", post))
            except Exception as error:
                failures.append(type(error).__name__)
            finally:
                completed.set()
        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        self.addCleanup(lambda: worker.join(4))
        return (HTTPSTransport("127.0.0.1", port=listener.getsockname()[1]),
                request_read, completed, failures, peer)

    def test_real_self_signed_tls_and_no_plaintext_or_retry(self):
        captured = []
        def handler(wire):
            captured.append(wire.recv(8192))
            body = b'{"model":"sa5"}'
            wire.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(body)).encode()
                         + b"\r\nConnection: close\r\n\r\n" + body)
        transport, complete, failures = self.server(handler)
        exchange = Exchange()
        try:
            reply = transport.run(exchange, "GET", "/api/v2/device", None, self.secret(), None, 2)
        finally:
            exchange.close(completed=True)
        self.assertTrue(complete.wait(2))
        self.assertFalse(failures)
        self.assertEqual(reply.body, {"model": "sa5"})
        self.assertIn(b"Authorization: Basic ", captured[0])
        self.assertIn(b"GET /api/v2/device HTTP/1.1", captured[0])
        self.assertFalse(exchange.evidence.verified)
        self.assertFalse(exchange.evidence.linger_zero)
        self.assertEqual(exchange.wire.fileno(), -1)
        self.assertTrue(exchange.response_file.closed)

    def test_real_unauthorized_response_flushes_and_closes_unread_file(self):
        def handler(wire):
            wire.recv(8192)
            wire.sendall(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 2\r\n\r\n{}")
        transport, complete, failures = self.server(handler)
        exchange = Exchange()
        try:
            reply = transport.run(exchange, "GET", "/api/v2/device", None, self.secret(), None, 2)
            self.assertEqual(reply.status, 401)
            self.assertFalse(exchange.response_file.closed)
        finally:
            exchange.close(completed=True)
        self.assertTrue(complete.wait(2))
        self.assertFalse(failures)
        self.assertTrue(exchange.response_file.closed)
        self.assertFalse(exchange.evidence.verified)

    def test_real_chunked_response_uses_bounded_file_and_closes(self):
        def handler(wire):
            wire.recv(8192)
            wire.sendall(b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n'
                         b'8\r\n{"model"\r\n7\r\n:"sa5"}\r\n0\r\n\r\n')
        transport, complete, failures = self.server(handler)
        exchange = Exchange()
        try:
            reply = transport.run(exchange, "GET", "/api/v2/device", None, self.secret(), None, 2)
        finally:
            exchange.close(completed=True)
        self.assertEqual(reply.body, {"model": "sa5"})
        self.assertTrue(complete.wait(2))
        self.assertFalse(failures)
        self.assertTrue(exchange.response_file.closed)
        self.assertFalse(exchange.evidence.verified)

    def test_completed_exchange_closes_gracefully_on_the_wire(self):
        def handler(tls, flush):
            tls.write(b'HTTP/1.1 200 OK\r\nContent-Length: 15\r\n\r\n{"model":"sa5"}')
            flush()
        transport, _, complete, failures, peer = self.raw_tls_server(handler, ssl.TLSVersion.TLSv1_3)
        exchange = Exchange()
        try:
            reply = transport.run(exchange, "GET", "/api/v2/device", None, self.secret(), None, 2)
        finally:
            exchange.close(completed=True)
        self.assertEqual(reply.body, {"model": "sa5"})
        self.assertTrue(complete.wait(2))
        self.assertFalse(failures)
        self.assertEqual(peer, [("FIN", b"")])
        self.assertFalse(exchange.evidence.verified)

    def test_adapter_request_wires_completed_fin_and_aborted_rst(self):
        for version in (ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3):
            for abort in (False, True):
                with self.subTest(version=version, abort=abort):
                    def handler(tls, flush):
                        if not abort:
                            tls.write(b'HTTP/1.1 200 OK\r\nContent-Length: 15\r\n\r\n{"model":"sa5"}')
                            flush()
                    transport, request_read, complete, failures, peer = self.raw_tls_server(handler, version)
                    adapter = self.make_adapter(ManualClock())
                    adapter._transport = transport
                    if abort:
                        # Cancel only after the actual HTTP request reached the
                        # peer. This drives _request's real read-abort path.
                        context_ready = threading.Event()
                        class DeadlineWait:
                            def wait(self, timeout):
                                context_ready.set()
                                if not request_read.wait(2):
                                    raise AssertionError("peer did not receive request")
                                return False
                            def set(self):
                                pass
                        original = Exchange
                        def exchange():
                            job = original()
                            job.received = DeadlineWait()
                            return job
                        with patch("service.adapters.lametric_sky.Exchange", side_effect=exchange):
                            self.assertRefused("deadline-exceeded", lambda: partial(sky_request, adapter)("GET", "/api/v2/device"))
                        self.assertTrue(context_ready.is_set())
                        self.assertTrue(adapter._active["job"].done.is_set())
                        self.assertTrue(adapter._active["job"].evidence.verified)
                        self.assertFalse(adapter._active["job"].evidence.fallback_close)
                    else:
                        reply = partial(sky_request, adapter)("GET", "/api/v2/device")
                        self.assertEqual(reply.body, {"model": "sa5"})
                    self.assertTrue(complete.wait(2))
                    self.assertFalse(failures)
                    self.assertEqual(peer, [("RST" if abort else "FIN", b"")])

    def test_real_transport_rechecks_permit_before_any_auth_bytes(self):
        for version in (ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3):
            with self.subTest(version=version):
                transport, handshake_complete, complete, failures, peer = self.raw_tls_server(
                    lambda tls, flush: None, version, expect_request=False)
                exchange = Exchange()
                def refused_permit():
                    if not handshake_complete.wait(2):
                        raise AssertionError("peer did not complete TLS handshake")
                    return False
                exchange.permitted = refused_permit
                try:
                    self.assertRefused("deadline-exceeded", lambda: transport.run(
                        exchange, "GET", "/api/v2/device", None, self.secret(), None, 2))
                finally:
                    exchange.close()
                self.assertTrue(complete.wait(2), "refused TLS peer must not hang")
                self.assertFalse(failures)
                self.assertEqual(peer, [("RST", b"")])
                self.assertFalse(exchange.transmitted)
                self.assertTrue(exchange.evidence.verified)

    def test_pin_mismatch_transmits_zero_http_auth_bytes(self):
        captured = []
        def handler(wire):
            try:
                captured.append(wire.recv(8192))
            except OSError:
                captured.append(b"")
        transport, complete, failures = self.server(handler)
        exchange = Exchange()
        try:
            self.assertRefused("not-paired", lambda: transport.run(exchange, "GET", "/api/v2/device", None,
                                                                    self.secret(), "0" * 64, 2))
        finally:
            exchange.close()
        self.assertTrue(complete.wait(2))
        self.assertFalse(failures)
        self.assertEqual(captured, [b""])
        self.assertFalse(exchange.transmitted)

    def test_real_udp_raw_packet(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            receiver.bind(("127.0.0.1", 0))
            receiver.settimeout(2)
            packet = lmsp_packet("0"*32, 1, 1, b"\xff\x00\x80")
            self.assertTrue(HTTPSTransport().send(receiver.getsockname()[1], packet))
            received, _ = receiver.recvfrom(1024)
            self.assertEqual(received, packet)

    def test_abort_race_twenty_consecutive_tls_requests(self):
        for version in (ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3) * 20:
            transport, request_read, completed, failures, peer = self.raw_tls_server(
                lambda tls, flush: None, version)
            exchange = Exchange()
            def request():
                exchange.worker_id = threading.get_ident()
                try:
                    transport.run(exchange, "PUT", "/api/v2/device/stream/stop", {}, self.secret(), None, 33)
                except Exception:
                    pass
                finally:
                    exchange.close()
                    exchange.done.set()
            worker = threading.Thread(target=request, daemon=True)
            worker.start()
            self.assertTrue(request_read.wait(2))
            evidence = exchange.abort()
            self.assertTrue(exchange.done.is_set())
            self.assertTrue(evidence.verified)
            self.assertFalse(evidence.fallback_close)
            worker.join(1)
            self.assertTrue(completed.wait(2))
            self.assertFalse(failures)
            self.assertEqual(peer, [("RST", b"")])


if __name__ == "__main__":
    unittest.main()
