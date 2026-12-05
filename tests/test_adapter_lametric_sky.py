"""SKY conformance, custody, recovery, wire codecs and TEST-ONLY loopback TLS.

No device discovery or real-light access. Socket cases skip only bind EPERM
outside CI; set SKY_REQUIRE_LOOPBACK=1 to require them. No openssl at test time.
"""

from copy import deepcopy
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
    lmsp_packet, recovery_window, rgb888, warning_code,
)
from service.adapters.memory import ManualClock
from test_adapter_interface import AdapterConformance, ErrorAssertions

sys.path.insert(0, str(Path(__file__).parent / "fakes"))
from lametric_sky_fake import FakeWire, SkyFake


class SkyFixture(ErrorAssertions):
    def make_adapter(self, clock, listed_only=False):
        temporary = tempfile.TemporaryDirectory(prefix="sky-test-only-")
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        directory.chmod(0o700)
        key = directory / "owner-key-test-only"
        key.write_bytes(b"TEST-ONLY-PUBLIC-SYNTHETIC-DEVICE-KEY\n")
        key.chmod(0o600)
        state = directory / "state"
        state.mkdir(mode=0o700)
        transport = SkyFake(clock)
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

    def ready(self):
        self.clock = ManualClock()
        adapter = self.make_adapter(self.clock)
        adapter.refresh("health")
        adapter.refresh("layout")
        return adapter

    def frame(self, *, brightness=80):
        layout = self.adapter.read_layout()
        return ColourFrame(.125, PlaySettings(brightness=brightness), tuple(
            Sample(p["id"], {"hue": 90, "sat": 100}) for p in layout.path["points"]), layout.revision)

    def mutation(self, operation="start", *, deadline=None):
        path = "/api/v2/device/stream/" + operation
        return self.adapter._request("PUT", path, deepcopy(START_BODY) if operation == "start" else {},
                     target={"status": "receiving" if operation == "start" else "stopped"}, deadline=deadline)


class SkyConformance(SkyFixture, AdapterConformance, unittest.TestCase):
    """Runs the existing mixin verbatim against the production adapter boundary."""


class CustodyTests(SkyFixture, unittest.TestCase):
    def test_missing_and_rejected_key_are_needs_secret(self):
        adapter = self.ready()
        frame = self.frame()
        self.key.rename(self.key.with_name("saved-test-only"))
        adapter.invalidate("health")
        adapter.refresh("health")
        self.assertEqual(adapter.truth().state, "needs-secret")
        self.assertRefused("needs-secret", lambda: adapter.apply_colours(frame))
        self.assertFalse(adapter.pairing_status())
        self.assertRefused("needs-secret", adapter.pairing_start)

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
        adapter.refresh("health")
        self.assertNotIn(material, repr(adapter.last_outcome))
        self.assertNotIn(material, json.dumps(adapter.truth().connection))

    def test_auth_failure_and_certificate_mismatch_have_distinct_words(self):
        for fault in ("unauthorized", "forbidden"):
            adapter = self.ready()
            self.fake.fault = fault
            adapter.invalidate("health")
            adapter.refresh("health")
            self.assertEqual(adapter.truth().connection["blocked"], "needs-secret")
        adapter = self.ready()
        self.fake.fingerprint = "a" * 64
        count = len(self.fake.commands)
        adapter.invalidate("health")
        adapter.refresh("health")
        self.assertEqual(adapter.truth().connection["blocked"], "not-paired")
        self.assertEqual(len(self.fake.commands), count)  # pin checked before auth

    def test_tofu_saved_only_after_successful_model_validation(self):
        self.clock = ManualClock()
        adapter = self.make_adapter(self.clock)
        self.fake.model = "sa8"
        adapter.refresh("health")
        self.assertFalse(adapter.pairing_status())
        self.assertFalse((self.state_path / "sky-state.json").exists())
        self.fake.model = "sa5"
        self.clock.advance(1)
        adapter.invalidate("health")
        adapter.refresh("health")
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
        self.assertRefused("ambiguous-command", lambda: restored.set_power(False))
        self.assertEqual(path.read_text(), '{"version":2}')
        restored.refresh("health")
        self.assertFalse(restored.maintenance())
        self.clock.advance(5)
        self.assertTrue(restored.maintenance())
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
        self.assertTrue(adapter.maintenance())
        self.assertFalse(adapter.observe().ambiguous)
        adapter.start_stream()
        self.assertEqual(self.fake.commands[-1].operation, "write-start")


class ProtocolTests(SkyFixture, unittest.TestCase):
    def test_center_pixel_has_zero_position(self):
        adapter = self.ready()
        self.fake.stream["canvas"]["pixel"]["size"] = {"width": 1, "height": 1}
        self.clock.advance(5)
        adapter.refresh("layout")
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
        adapter.refresh("layout")
        self.assertEqual(adapter.read_layout().reason, "size-limit")
        self.assertFalse(adapter.capabilities().spatial)

    def test_udp_transposes_path_order_to_row_major_and_scales_once(self):
        adapter = self.ready()
        layout = adapter.read_layout()
        colours = {"pixel:0:0": {"hue": 0, "sat": 100}, "pixel:1:0": {"hue": 120, "sat": 100},
                   "pixel:0:1": {"hue": 240, "sat": 100}, "pixel:1:1": {"hue": 0, "sat": 0}}
        frame = ColourFrame(.2, PlaySettings(brightness=50),
                            tuple(Sample(p["id"], colours[p["id"]]) for p in layout.path["points"]), layout.revision)
        result = adapter.apply_colours(frame)
        self.assertEqual(self.fake.packets[-1][1][36:], bytes((128,0,0, 0,128,0, 0,0,128, 128,128,128)))
        self.assertEqual(result["sent"]["confirmation"], "handoff")
        self.assertEqual([c.operation for c in self.fake.commands].count("write-start"), 1)
        self.assertFalse(any(c.operation == "write-display" for c in self.fake.commands))
        self.clock.advance(.1)
        adapter.apply_colours(frame)
        self.assertEqual([c.operation for c in self.fake.commands].count("write-start"), 1)

    def test_rgb_hs_and_inherited_ct_vectors(self):
        self.assertEqual(rgb888({"hue": 0, "sat": 100}, 100), bytes((255, 0, 0)))
        self.assertEqual(rgb888({"hue": 180, "sat": 100}, 50), bytes((0, 128, 128)))
        self.assertEqual(rgb888({"ct": 370}, 100), bytes((255, 173, 89)))
        self.assertEqual(rgb888({"ct": 153}, 100), bytes((255, 249, 255)))

    def test_frames_at_most_ten_per_second_and_no_udp_uncertainty(self):
        adapter = self.ready()
        frame = self.frame()
        adapter.apply_colours(frame)
        self.assertRefused("deadline-exceeded", lambda: adapter.apply_colours(frame))
        self.clock.advance(.05)
        self.assertRefused("deadline-exceeded", lambda: adapter.apply_colours(frame))
        self.clock.advance(.049)
        self.assertRefused("deadline-exceeded", lambda: adapter.apply_colours(frame))
        self.clock.advance(.001)
        adapter.apply_colours(frame)
        self.assertFalse(adapter.observe().ambiguous)
        for _ in range(10):
            self.clock.advance(.1)
            adapter.apply_colours(frame)
        times = [at for at, _ in self.fake.packets]
        self.assertTrue(all(b-a >= .1-1e-10 for a,b in zip(times, times[1:])))
        self.clock.advance(.1)
        self.fake.udp_ok = False
        self.assertRefused("device-unreachable", lambda: adapter.apply_colours(frame))
        self.assertFalse(adapter.observe().ambiguous)

    def test_approximate_off_readback_and_start_restore_private_brightness(self):
        adapter = self.ready()
        adapter.apply_colours(self.frame())
        self.fake.display["brightness_limit"] = {"min": 5, "max": 90}
        self.clock.advance(5)
        adapter.refresh("current")
        adapter.set_power(False)
        self.assertEqual(self.fake.stream["status"], "stopped")
        self.assertEqual(self.fake.display["brightness"], 5)
        self.assertEqual(self.fake.display["brightness_mode"], "manual")
        self.assertEqual(adapter._state.data["saved"], {"brightness": 67, "brightness_mode": "manual"})
        operations = [c.operation for c in self.fake.commands]
        off = operations.index("write-stop")
        self.assertEqual(operations[off:off+3], ["write-stop", "write-display", "read-display"])
        self.clock.advance(1)
        adapter.set_power(True, colour={"hue": 0, "sat": 100})
        self.assertEqual(self.fake.display["brightness"], 67)
        self.assertIsNone(adapter._state.data["saved"])
        self.assertEqual([c.operation for c in self.fake.commands][-3:],
                         ["write-display", "read-display", "write-start"])
        self.assertIsNone(adapter.read_frame()["frame"])

    def test_default_and_off_do_not_depend_on_public_layout(self):
        adapter = self.ready()
        adapter._layout = None
        adapter.set_power(False)
        self.clock.advance(1)
        adapter.set_power(True)
        self.assertTrue(self.fake.packets)

    def test_auto_mode_off_uses_manual_minimum_and_restores_stored_brightness(self):
        adapter = self.ready()
        self.fake.display["brightness_mode"] = "auto"
        self.clock.advance(5)
        adapter.refresh("current")
        adapter.set_power(False)
        self.assertEqual(self.fake.display["brightness_mode"], "manual")
        self.assertEqual(self.fake.display["brightness"], 1)
        self.assertEqual(adapter._state.data["saved"], {"brightness": 67, "brightness_mode": "auto"})
        adapter.set_power(True)
        self.assertEqual(self.fake.display["brightness"], 67)
        self.assertEqual(self.fake.display["brightness_mode"], "auto")

    def test_scheduled_start_restores_brightness_before_first_evaluated_frame(self):
        adapter = self.ready()
        adapter.set_power(False)
        intent = adapter.capture_intent()
        adapter.start_stream(intent=intent)
        self.assertEqual(self.fake.display["brightness"], 67)
        self.assertEqual(self.fake.stream["status"], "receiving")
        self.assertFalse(self.fake.packets)
        adapter.apply_colours(self.frame(), intent=intent)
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
        adapter.set_power(False)
        self.assertFalse(adapter.observe().ambiguous)
        self.assertEqual(self.fake.display["brightness"], 1)

    def test_playback_end_stops_only_our_stream_without_a_display_look(self):
        adapter = self.ready()
        adapter.apply_colours(self.frame())
        count = len(self.fake.commands)
        adapter.stop_stream()
        self.assertEqual([c.operation for c in self.fake.commands][count:], ["write-stop"])
        self.assertEqual(self.fake.display["brightness"], 67)
        self.assertIsNone(adapter.read_frame()["frame"])
        adapter.stop_stream()
        self.assertEqual([c.operation for c in self.fake.commands][count:], ["write-stop"])

    def test_off_readback_mismatch_disables_on_off(self):
        adapter = self.ready()
        self.fake.display_writes_effective = False
        self.assertRefused("unsupported", lambda: adapter.set_power(False))
        self.assertFalse(adapter.capabilities().on_off)

    def test_invalid_display_disables_off_but_retains_canvas_colour(self):
        adapter = self.ready()
        self.fake.display = {"brightness": "unverifiable"}
        self.clock.advance(5)
        adapter.refresh("layout")
        self.assertFalse(adapter.capabilities().on_off)
        self.assertTrue(adapter.capabilities().colour)
        self.assertTrue(adapter.capabilities().spatial)
        self.assertRefused("unsupported", lambda: adapter.set_power(False))
        adapter.apply_colours(self.frame())
        self.assertTrue(self.fake.packets)

    def test_http_one_per_second_includes_all_readbacks(self):
        adapter = self.ready()
        adapter.set_power(False)
        adapter.set_power(True)
        times = [command.at for command in self.fake.commands]
        self.assertTrue(all(b-a >= 1-1e-10 for a,b in zip(times, times[1:])))

    def test_default_native_brightness_is_scaled_once(self):
        adapter = self.ready()
        adapter.set_power(True, colour={"hue": 0, "sat": 0}, brightness=1)
        self.assertEqual(self.fake.packets[-1][1][36:], b"\x01" * 12)

    def test_brightness_divergence_cancels_without_restoration(self):
        adapter = self.ready()
        adapter.apply_colours(self.frame())
        self.fake.display["brightness"] = 23
        self.clock.advance(5)
        adapter.refresh("current")
        self.assertIsNone(adapter.read_frame()["frame"])
        self.assertTrue(self.cancellations)
        self.assertFalse(any(c.operation == "write-display" for c in self.fake.commands))
        self.assertEqual(self.foreign_ends, [{"reason": "foreign", "look": "none"}])

    def test_cancelled_intent_cannot_dispatch_a_queued_frame(self):
        adapter = self.ready()
        frame = self.frame()
        intent = adapter.capture_intent()
        adapter.set_power(False)
        count = len(self.fake.commands)
        self.assertRefused("deadline-exceeded", lambda: adapter.apply_colours(frame, intent=intent))
        self.assertEqual(len(self.fake.commands), count)
        self.assertFalse(self.fake.packets)

    def test_canvas_size_change_cancels_and_refuses_old_layout(self):
        adapter = self.ready()
        frame = self.frame()
        adapter.apply_colours(frame)
        self.fake.stream["canvas"]["pixel"]["size"] = {"width": 3, "height": 2}
        self.clock.advance(5)
        adapter.refresh("current")
        self.assertEqual(adapter.read_layout().reason, "invalid-layout")
        self.assertRefused("unsupported", lambda: adapter.apply_colours(frame))
        self.assertIsNone(adapter.read_frame()["frame"])

    def test_sky_network_binding_cannot_select_plain_http_or_nonstandard_remote_port(self):
        for address, port in (("http://192.0.2.1", 4343), ("device.example", 4343),
                              ("192.0.2.1", 8080), ("192.0.2.1", True)):
            self.assertRefused("bad-request", lambda: HTTPSTransport(address, port=port))

    def test_poll_floor_and_explicit_invalidation(self):
        adapter = self.ready()
        count = len(self.fake.commands)
        observed = adapter.observe()
        adapter.refresh("health")
        self.assertTrue(adapter.observation_skipped)
        self.assertEqual(len(self.fake.commands), count)
        self.assertEqual(adapter.observe(), observed)
        adapter.invalidate("health")
        adapter.refresh("health")
        self.assertEqual(len(self.fake.commands), count + 1)

    def test_foreign_stream_never_stopped_or_overwritten(self):
        adapter = self.ready()
        self.fake.stream["status"] = "receiving"
        self.clock.advance(5)
        adapter.refresh("current")
        count = len(self.fake.commands)
        self.assertRefused("syncing", lambda: adapter.set_power(False))
        self.assertRefused("syncing", lambda: adapter.apply_colours(self.frame()))
        self.assertEqual(len(self.fake.commands), count)
        self.assertTrue(self.cancellations)
        self.assertEqual(self.foreign_ends, [{"reason": "foreign", "look": "none"}])

    def test_observed_stopped_cancels_without_compensating_write(self):
        adapter = self.ready()
        adapter.apply_colours(self.frame())
        self.fake.stream["status"] = "stopped"
        self.clock.advance(5)
        adapter.refresh("current")
        self.assertIsNone(adapter._session)
        self.assertIsNone(adapter.read_frame()["frame"])
        self.assertEqual([c.operation for c in self.fake.commands][-2:], ["read-stream", "read-display"])
        self.assertEqual(self.foreign_ends, [{"reason": "foreign", "look": "none"}])

    def test_effects_unsupported_and_warning_allowlist(self):
        adapter = self.ready()
        self.assertEqual((adapter.read_effects().status, adapter.read_effects().reason),
                         ("unsupported", "not-supported"))
        self.assertFalse(adapter.capabilities().effects)
        self.assertRefused("unsupported", lambda: adapter.play_effect("sky:"+"a"*64, PlaySettings()))
        self.assertEqual(warning_code("raw device identifier or message"), "unknown-warning")
        self.assertEqual(warning_code({"untrusted": "value"}), "unknown-warning")

    def test_control_error_precedence_also_applies_to_unsupported_effects(self):
        adapter = self.ready()
        adapter._obs = replace(adapter._obs, external_sync=True, ambiguous=True)
        self.assertRefused("syncing", lambda: adapter.play_effect("unused", PlaySettings()))
        adapter._obs = replace(adapter._obs, external_sync=False)
        self.assertRefused("ambiguous-command", lambda: adapter.play_effect("unused", PlaySettings()))

    def test_listed_only_has_zero_transport_or_local_cancellation(self):
        self.clock = ManualClock()
        adapter = self.make_adapter(self.clock, True)
        for surface in ("health", "layout", "current", "effect-list"):
            adapter.refresh(surface)
        self.assertRefused("listed-only", lambda: adapter.set_power(False))
        self.assertEqual((self.fake.commands, self.fake.packets, self.cancellations), ([], [], []))
        self.assertEqual(adapter.read_layout().reason, "listed-only")


class RecoveryTests(SkyFixture, unittest.TestCase):
    def observe_display(self, brightness):
        self.fake.display["brightness"] = brightness
        self.adapter.invalidate("current")
        self.adapter.refresh("current")

    def cleared_display(self, brightness):
        adapter = self.adapter
        self.fake.fault, self.fake.fault_operation = "malformed", "write-display"
        target = {"brightness": brightness, "brightness_mode": "manual"}
        self.assertRefused("ambiguous-command", lambda: adapter._request(
            "PUT", "/api/v2/device/display", target, target=target))
        self.fake.fault = None
        self.fake.display["brightness"] = 67
        self.clock.advance(max(0, adapter._recovery_after - self.clock().mono))
        self.assertTrue(adapter.maintenance())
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
            self.assertFalse(adapter.maintenance())
            self.assertEqual(len(self.fake.commands), count)
            self.clock.advance(.001)
            self.assertTrue(adapter.maintenance())
            self.assertFalse(adapter.observe().ambiguous)
            self.assertIsNone(adapter.read_frame()["frame"])
            self.assertIsNone(adapter._session)
        adapter.invalidate("health")
        adapter.refresh("health")
        adapter.start_stream()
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
        self.assertTrue(adapter.maintenance())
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
        self.assertRefused("ambiguous-command", lambda: adapter._request(
            "PUT", "/api/v2/device/display", target, target=target))
        self.fake.fault = None
        self.clock.advance(5)
        self.assertTrue(adapter.maintenance())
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
        self.assertFalse(adapter.maintenance())
        self.clock.advance(max(0, adapter._recovery_after - self.clock().mono))
        self.assertTrue(adapter.maintenance())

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
        self.assertFalse(adapter.maintenance())
        self.assertTrue(fired)
        self.assertGreater(adapter._epoch, old_epoch)
        self.assertTrue(adapter.observe().ambiguous)
        self.assertIsNotNone(adapter._state.data["pending"])
        self.assertEqual(adapter._state.data["recovery"]["k"], 2)

    def test_running_suspicion_ends_foreign_none_without_any_output(self):
        adapter = self.ready()
        self.cleared_display(10)
        adapter.apply_colours(self.frame())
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
        adapter.refresh("health")
        self.assertFalse(adapter.maintenance())  # recovery stop, never a look
        self.assertEqual(self.fake.commands[-1].operation, "write-stop")
        self.assertEqual(len(self.fake.packets), before[1])
        self.clock.advance(max(0, adapter._recovery_after - self.clock().mono))
        self.assertTrue(adapter.maintenance())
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
        self.assertFalse(adapter.maintenance())  # backoff alone cannot retire a live write
        self.assertTrue(adapter._abort_context(context).verified)
        self.assertTrue(context["job"].done.is_set())
        self.assertTrue(adapter._state.data["pending"]["aborted"])
        self.fake.fault = None
        self.fake.stream["status"] = "stopped"
        self.clock.advance(max(0, adapter._recovery_after - self.clock().mono))
        self.assertTrue(adapter.maintenance())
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
        restored.refresh("health")
        restored.refresh("current")
        self.assertEqual(restored._state.data["recovery"]["k"], 1)
        self.assertFalse(restored.maintenance())
        clock.advance(10)
        self.assertTrue(restored.maintenance())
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
            self.assertTrue(adapter.maintenance())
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
        self.assertFalse(adapter.maintenance())
        self.assertEqual(len(adapter._monitors), MAX_MONITORS)
        self.assertTrue(adapter.observe().ambiguous)
        self.clock.advance(601)
        self.assertTrue(adapter.maintenance())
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
        self.assertRefused("device-unreachable", lambda: adapter.apply_colours(self.frame()))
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
        adapter.refresh("health")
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
        self.assertFalse(restored.maintenance())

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

    def uncertain_closed(self):
        adapter = self.ready()
        self.fake.fault, self.fake.fault_operation = "malformed", "write-start"
        self.assertRefused("ambiguous-command", self.mutation)
        self.fake.fault = None
        self.fake.stream["status"] = "stopped"
        return adapter

    def test_first_complete_post_s_observation_clears_stopped_by_relaxation(self):
        adapter = self.uncertain_closed()
        count = len(self.fake.commands)
        self.clock.advance(SKY_SETTLE_SECONDS - .001)
        self.assertFalse(adapter.maintenance())
        self.assertEqual(len(self.fake.commands), count)
        self.clock.advance(.001)
        self.assertTrue(adapter.maintenance())
        self.assertFalse(adapter.observe().ambiguous)
        self.assertIsNone(adapter.read_frame()["frame"])
        self.assertIsNone(adapter._state.data["pending"])
        self.assertIn("cleared-by-relaxation", self.warnings)
        self.assertEqual([c.operation for c in self.fake.commands][-2:], ["read-stream", "read-display"])

    def test_unowned_receiving_stream_is_never_stopped_during_recovery(self):
        adapter = self.uncertain_closed()
        adapter._state.update(owned=None)  # confirmed prior stop, now a foreign client
        self.fake.stream["status"] = "receiving"
        self.clock.advance(5)
        count = len(self.fake.commands)
        self.assertTrue(adapter.maintenance())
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
        self.assertFalse(adapter.maintenance())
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
        self.assertFalse(adapter.maintenance())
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
        self.assertFalse(adapter.maintenance())
        self.assertEqual(adapter._monitors, [])
        clock = ManualClock(mono=0)
        restored = LaMetricSkyAdapter(AdapterConfig("sky", "lametric-sky"), key_file=self.key,
                   state_directory=self.state_path, transport=self.fake, clock=clock,
                   budget=SkyBudget(clock, clock.advance))
        self.assertTrue(restored.observe().ambiguous)
        self.assertEqual(restored._monitors, [])
        adapter._state.update = update
        self.clock.advance(10)
        self.assertTrue(adapter.maintenance())
        self.assertEqual(adapter._monitors[0]["until"], self.clock().mono + 600)

    def test_relaxation_monitor_survives_restart_without_reusing_monotonic_time(self):
        adapter = self.uncertain_closed()
        self.clock.advance(5)
        self.assertTrue(adapter.maintenance())
        restarted_clock = ManualClock(mono=0)
        restored = LaMetricSkyAdapter(AdapterConfig("sky", "lametric-sky"), key_file=self.key,
                   state_directory=self.state_path, transport=self.fake, clock=restarted_clock,
                   budget=SkyBudget(restarted_clock, restarted_clock.advance))
        self.assertEqual(restored._monitors[0]["until"], 600)
        self.fake.stream["status"] = "receiving"
        restored.refresh("health")
        restored.refresh("current")
        self.assertTrue(restored.observe().ambiguous)
        self.assertEqual(restored._state.data["recovery"]["k"], 1)
        self.assertEqual(restored._recovery_after, restarted_clock().mono + 10)

    def test_suspected_late_write_requarantines_and_recovers_automatically(self):
        adapter = self.uncertain_closed()
        self.clock.advance(5)
        self.assertTrue(adapter.maintenance())
        self.fake.stream["status"] = "receiving"
        self.clock.advance(5)
        adapter.refresh("current")
        self.assertTrue(adapter.observe().ambiguous)
        self.assertEqual(adapter._state.data["recovery"]["k"], 1)
        self.assertIn("suspected-late-write", self.warnings)
        self.assertFalse(adapter.maintenance())
        self.fake.stream["status"] = "stopped"
        self.clock.advance(10)
        self.assertTrue(adapter.maintenance())
        self.assertFalse(adapter.observe().ambiguous)
        self.assertIsNone(adapter.read_frame()["frame"])

    def test_skip_preserves_health_timestamp_layout_failure_and_stays_due(self):
        adapter = self.ready()
        self.clock.advance(5)
        before = adapter.observe()
        cache = adapter._layout
        self.assertTrue(adapter._budget._permit.acquire(blocking=False))
        try:
            adapter.refresh("health")
            adapter.refresh("layout")
        finally:
            adapter._budget.release()
        self.assertTrue(adapter.observation_skipped)
        self.assertEqual(adapter.observe(), before)
        self.assertEqual(adapter._layout, cache)
        adapter.refresh("health")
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
            self.assertRefused("deadline-exceeded", lambda: adapter.set_power(False))
        finally:
            adapter._budget.release()
        self.assertTrue(seen)
        self.assertTrue(all(unlocked and cancelled for unlocked, cancelled in seen))
        self.assertEqual(adapter.last_outcome.classification, "not sent")

    def test_retry_after_limits_all_requests_and_no_upstream_word_leaks(self):
        adapter = self.ready()
        self.fake.fault, self.fake.fault_operation = "throttle", "read-device"
        adapter.invalidate("health")
        adapter.refresh("health")
        before = len(self.fake.commands)
        self.fake.fault = None
        adapter.refresh("health")
        self.assertTrue(adapter.observation_skipped)
        self.assertEqual(len(self.fake.commands), before)
        self.clock.advance(12)
        adapter.refresh("health")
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
        adapter.refresh("health")
        self.clock.advance(max(0, adapter._recovery_after - self.clock().mono))
        count = len(self.fake.commands)
        self.assertFalse(adapter.maintenance())  # guarded recovery stop, then S
        self.assertEqual([c.operation for c in self.fake.commands[count:]],
                         ["read-stream", "read-display", "write-stop"])
        self.assertIsNone(adapter._state.data["owned"])
        self.assertTrue(adapter.observe().ambiguous)
        self.clock.advance(max(0, adapter._recovery_after - self.clock().mono))
        self.assertTrue(adapter.maintenance())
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
        adapter.apply_colours(self.frame())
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
        adapter.start_stream()
        self.assertEqual(records[0]["owned"], dict(dispatch=records[0]["pending"]["dispatch"],
                                                  session_id=None, port=None))
        state = PrivateState(self.state_path)
        self.assertEqual(state.data["owned"]["session_id"], self.fake.session)
        self.assertEqual((self.state_path / "sky-state.json").stat().st_mode & 0o777, 0o600)
        adapter.stop_stream()
        self.assertIsNone(PrivateState(self.state_path).data["owned"])

    def test_restart_during_playback_recovers_only_our_stream_without_replay(self):
        adapter = self.ready()
        adapter.apply_colours(self.frame())
        packets = len(self.fake.packets)
        restored = self.restart()
        self.assertTrue(restored.observe().ambiguous)
        self.recover_owned(restored)
        self.assertEqual(len(self.fake.packets), packets)
        restored.refresh("layout")
        restored.apply_colours(self.frame())  # fresh intent only
        self.assertEqual(len(self.fake.packets), packets + 1)

    def test_uncertain_stop_not_applied_can_stop_our_persisted_stream(self):
        adapter = self.ready()
        adapter.start_stream()
        run = self.fake.run
        def dropped(*args):
            reply = run(*args)
            if args[2].endswith("/stop"):
                self.fake.stream["status"] = "receiving"
                return Reply(200, {"success": "invalid"}, reply.fingerprint)
            return reply
        self.fake.run = dropped
        self.assertRefused("ambiguous-command", adapter.stop_stream)
        self.assertIsNotNone(PrivateState(self.state_path).data["owned"])
        self.fake.run = run
        self.recover_owned(adapter)

    def test_pre_window_stopped_observation_does_not_forget_pending_start(self):
        adapter = self.ready()
        self.fake.fault, self.fake.fault_operation = "malformed", "write-start"
        self.assertRefused("ambiguous-command", self.mutation)
        self.fake.fault = None
        self.fake.stream["status"] = "stopped"
        adapter.refresh("current")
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
        restored.refresh("health")
        self.clock.advance(4.999)
        self.assertFalse(restored.maintenance())
        self.clock.advance(.001)
        self.assertTrue(restored.maintenance())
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
                adapter.set_power(False)
                self.clock.advance(5)
                adapter.refresh("current")
                self.clock.advance(1)
                run = self.fake.run
                def slow(*args):
                    self.clock.advance(latency)
                    return run(*args)
                self.fake.run = slow
                start = self.clock().mono
                adapter.apply_colours(self.frame())
                self.assertLessEqual(self.clock().mono - start, 3)
                self.assertEqual([c.operation for c in self.fake.commands][-3:],
                                 ["write-display", "read-display", "write-start"])
                self.assertIsNone(adapter._state.data["saved"])

    def test_too_little_start_budget_writes_neither_restore_nor_stream(self):
        adapter = self.ready()
        adapter.set_power(False)
        before = len(self.fake.commands)
        saved = deepcopy(adapter._state.data["saved"])
        self.assertRefused("deadline-exceeded", lambda: adapter._start_stream(
            adapter._generation, self.clock().mono + 1.5))
        self.assertEqual(len(self.fake.commands), before)
        self.assertEqual(adapter._state.data["saved"], saved)

    def test_owner_brightness_change_while_off_cancels_saved_restore(self):
        adapter = self.ready()
        adapter.set_power(False)
        self.fake.display.update(brightness=30, brightness_mode="auto")
        self.clock.advance(5)
        adapter.refresh("current")
        count = len(self.fake.commands)
        adapter.start_stream()
        self.assertEqual(self.fake.display["brightness"], 30)
        self.assertEqual(self.fake.display["brightness_mode"], "auto")
        self.assertFalse(any(c.operation == "write-display" for c in self.fake.commands[count:]))
        self.assertEqual(self.foreign_ends, [{"reason": "foreign", "look": "none"}])

    def test_limit_without_range_supports_approximate_off(self):
        adapter = self.ready()
        self.fake.display.pop("brightness_range")
        self.fake.display["brightness_limit"] = {"min": 5, "max": 100}
        adapter.refresh("current")
        self.assertTrue(adapter.capabilities().on_off)
        adapter.set_power(False)
        self.assertEqual(self.fake.display["brightness"], 5)

    def test_hung_read_releases_permit_without_write_drain(self):
        adapter = self.ready()
        self.clock.advance(1)
        self.fake.fault, self.fake.fault_operation = "wait", "read-stream"
        self.assertRefused("deadline-exceeded", lambda: adapter._request(
            "GET", "/api/v2/device/stream", deadline=self.clock().mono + .3))
        self.assertTrue(self.fake.entered.is_set())
        self.assertTrue(adapter._active["job"].done.is_set())
        self.assertTrue(adapter._budget._permit.acquire(blocking=False))
        adapter._budget.release()
        self.assertFalse(adapter.observe().ambiguous)
        self.fake.fault = None
        adapter.set_power(False)

    def test_private_repair_flag_changes_pin_without_erasing_recovery(self):
        adapter = self.ready()
        adapter.start_stream()
        recovery = PrivateState(self.state_path).data
        self.fake.fingerprint = "a" * 64
        adapter.invalidate("health")
        adapter.refresh("health")
        self.assertEqual(adapter.truth().connection["blocked"], "not-paired")
        restored = LaMetricSkyAdapter(AdapterConfig("sky", "lametric-sky"), key_file=self.key,
            state_directory=self.state_path, transport=self.fake, clock=self.clock,
            budget=SkyBudget(self.clock, self.clock.advance), reset_pin=True)
        self.assertEqual(restored._state.data["owned"], recovery["owned"])
        restored.refresh("health")
        self.assertTrue(restored.pairing_status())
        self.assertEqual(json.loads((self.state_path / "sky-pin.json").read_text())["pin"], "a" * 64)
        self.assertTrue(restored.observe().ambiguous)

    def test_bad_separate_pin_refuses_tofu_until_explicit_private_reset(self):
        self.ready()
        (self.state_path / "sky-pin.json").write_text("invalid pin record")
        adapter = self.restart()
        before = len(self.fake.commands)
        adapter.refresh("health")
        self.assertEqual(adapter.truth().connection["blocked"], "not-paired")
        self.assertEqual(len(self.fake.commands), before)
        with self.assertRaises(AdapterError):
            LaMetricSkyAdapter(AdapterConfig("sky", "lametric-sky"), key_file=self.key,
                state_directory=self.state_path, reset_pin="true")

    def test_recovery_stop_rechecks_guard_after_transport_preparation(self):
        adapter = self.ready()
        adapter.start_stream()
        adapter = self.restart()
        adapter.refresh("health")
        self.clock.advance(5)
        run = self.fake.run
        def delayed(*args):
            if args[2].endswith("/stop"):
                self.clock.advance(31)  # health expires during TLS preparation
            return run(*args)
        self.fake.run = delayed
        self.assertFalse(adapter.maintenance())
        self.assertTrue(adapter.observe().ambiguous)
        self.assertEqual(self.fake.stream["status"], "receiving")
        self.assertFalse(any(c.operation == "write-stop" for c in self.fake.commands))
        self.fake.run = run
        self.recover_owned(adapter)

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
        restored.refresh("health")
        self.clock.advance(5)
        self.assertTrue(restored.maintenance())
        self.assertEqual(restored._pin.data["pin"], self.fake.fingerprint)

    def test_corrupt_state_with_foreign_stream_rebuilds_without_stopping_it(self):
        self.ready()
        path = self.state_path / "sky-state.json"
        path.write_text("corrupt recovery")
        path.chmod(0o600)
        self.fake.stream["status"] = "receiving"
        restored = self.restart()
        restored.refresh("health")
        self.clock.advance(5)
        self.assertTrue(restored.maintenance())
        self.assertFalse(restored.observe().ambiguous)
        self.assertEqual(restored.truth().state, "syncing")
        self.assertFalse(any(c.operation == "write-stop" for c in self.fake.commands))

    def test_failed_clearance_stays_quarantined_then_retries_durability(self):
        adapter = self.ready()
        adapter._state.update(pending=dict(target={"status": "stopped"}, aborted=False,
                                          dispatch="a" * 32, watch=True))
        adapter = self.restart()
        adapter.refresh("health")
        self.clock.advance(5)
        update = adapter._state.update
        def fail_retirement(**changes):
            if "pending" in changes and changes["pending"] is None:
                with patch("service.adapters.lametric_sky.os.fsync", side_effect=OSError("synthetic")):
                    return update(**changes)
            return update(**changes)
        with patch.object(adapter._state, "update", side_effect=fail_retirement):
            self.assertFalse(adapter.maintenance())
        self.assertTrue(adapter.observe().ambiguous)
        self.clock.advance(5)
        self.assertTrue(adapter.maintenance())
        self.assertFalse(adapter.observe().ambiguous)

    def test_observation_racing_retirement_keeps_a_recoverable_journal(self):
        adapter = self.ready()
        adapter._state.update(pending=dict(target={"status": "stopped"}, aborted=False,
                                          dispatch="a" * 32, watch=True))
        adapter = self.restart()
        adapter.refresh("health")
        self.clock.advance(5)
        update = adapter._state.update
        def race(**changes):
            result = update(**changes)
            if "pending" in changes and changes["pending"] is None:
                adapter._observation_serial += 1
            return result
        with patch.object(adapter._state, "update", side_effect=race):
            self.assertFalse(adapter.maintenance())
        self.assertTrue(adapter.observe().ambiguous)
        self.assertIsNotNone(PrivateState(self.state_path).data["pending"])
        self.clock.advance(5)
        self.assertTrue(adapter.maintenance())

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
                    adapter.start_stream()
                call = {"start": adapter.start_stream, "stop": adapter.stop_stream,
                        "off": lambda: adapter.set_power(False)}[operation]
                with patch("service.adapters.lametric_sky.os.fsync", side_effect=OSError("synthetic")):
                    self.assertRefused("internal", call)
                self.assertTrue(adapter.observe().ambiguous)
                if operation == "stop":
                    self.recover_owned(adapter)
                else:
                    self.clock.advance(5)
                    self.assertTrue(adapter.maintenance())
                self.assertFalse(adapter.observe().ambiguous)


class RealLoopbackTests(ErrorAssertions, unittest.TestCase):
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
        context.load_cert_chain(fixture / "cert.pem", fixture / "key.pem")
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

    def raw_tls_server(self, handler, version):
        """MemoryBIO TLS: inspect every TCP byte after the complete request.

        SSLSocket.recv can hide TLS alerts/EOF; it cannot prove RST-only.
        """
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(3)
        self.addCleanup(listener.close)
        fixture = Path(__file__).parent / "fixtures" / "lametric-sky-test-only"
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(fixture / "cert.pem", fixture / "key.pem")
        context.minimum_version = context.maximum_version = version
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
                    while True:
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

    def test_real_transport_rechecks_permit_before_any_auth_bytes(self):
        captured = []
        def handler(wire):
            try:
                data = wire.recv(8192)
            except ConnectionResetError:
                data = b""
            captured.append(data)
            if data:
                wire.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 15\r\n\r\n{"model":"sa5"}')
        transport, complete, failures = self.server(handler)
        exchange = Exchange()
        exchange.permitted = lambda: False
        try:
            self.assertRefused("deadline-exceeded", lambda: transport.run(
                exchange, "GET", "/api/v2/device", None, self.secret(), None, 2))
        finally:
            exchange.close()
        self.assertTrue(complete.wait(2))
        self.assertFalse(failures)
        self.assertEqual(captured, [b""])
        self.assertFalse(exchange.transmitted)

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
