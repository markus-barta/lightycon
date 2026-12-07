"""Attended one-shot against synthetic CLIP and loopback DTLS only."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import asdict
import fcntl
import io
import json
import logging
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from service import hue_stream_check as check, v3_runtime as v3
from service.adapters import hue, hue_dtls, hue_stream
from fakes.hue_bridge_fake import HueTLSFake, ref
from test_hue_dtls import dtls_server, receive, IDENTITY, TEST_PSK
from test_hue_stream import ClipModel, ROOT
from test_v3_runtime import Files, light


class Bridge(ClipModel):
    def __init__(self):
        super().__init__()
        self.foreign_start = "preserve"
        self.end_delays = [.75, 2.5]
        self.ends, self.release_at = [], None
        self.end_state = "changed"
        self.fail_restore = False
        for index, row in enumerate(self.resources["light"]):
            row["color_temperature"]["mirek_valid"] = True
            row["dimming"]["brightness"] = 60 + index

    def end(self, lost):
        self.ends.append((lost, self.clock().mono))
        delay = self.end_delays[len(self.ends) - 1]
        self.release_at = None if delay is None else self.clock().mono + delay

    def request(self, method, path, body=None, **kwargs):
        if self.release_at is not None and self.clock().mono >= self.release_at:
            self.idle()
            self.release_at = None
            if self.end_state != "restored":
                for row in self.resources["light"]:
                    row["on"]["on"] = self.end_state != "off"
                    row["dimming"]["brightness"] = 5
        if method == "PUT" and path.startswith(ROOT + "/") and self.area()["status"] == "active":
            if self.foreign_start == "reject":
                self.actions.append(body["action"])
                return hue.ClipReply(403, dict(errors=[dict(description="synthetic-private-refusal")], data=[]))
            if self.foreign_start == "steal":
                self.area()["active_streamer"] = dict(rid=IDENTITY, rtype="auth_v1")
        if method == "PUT" and "/light/" in path and self.fail_restore:
            return hue.ClipReply(403, dict(errors=[dict(description="synthetic-private-refusal")], data=[]))
        result = super().request(method, path, body, **kwargs)
        if method == "PUT" and "/light/" in path:
            row = next(r for r in self.resources["light"] if r["id"] == path.rsplit("/", 1)[1])
            if "color_temperature" in body:
                row["color_temperature"]["mirek_valid"] = True
            if "color" in body:
                row["color_temperature"].update(mirek=None, mirek_valid=False)
        return result


class Session:
    def __init__(self, bridge):
        self.bridge, self.frames, self.closed, self.notified = bridge, [], False, False
        self._lib = SimpleNamespace(SSL_shutdown=self.notify)

    def notify(self, _):
        self.notified = True
        return 0

    def write(self, frame, *, timeout):
        if self.closed:
            raise hue.AdapterError("device-unreachable")
        self.frames.append((self.bridge.clock().mono, frame))

    def close(self):
        if not self.closed:
            self._lib.SSL_shutdown(None)
            self.closed = True
            self.bridge.end(not self.notified)


class Library:
    def __init__(self, bridge):
        self.bridge, self.sessions = bridge, []

    def connect(self, *args, **kwargs):
        session = Session(self.bridge)
        self.sessions.append(session)
        return session


class Fixture:
    def setUp(self):
        self.files, self.model = Files(), Bridge()
        self.addCleanup(self.files.close)
        self.library = Library(self.model)
        self.recovery = self.files.root / "recovery"
        self.recovery.mkdir(mode=0o700)
        self.row = light("area", "hue", index=2)
        self.row.update(devices=[dict(mac=HueTLSFake.bridge_mac)], options=dict(
            bridge_id=HueTLSFake.bridge_id, bridge_mac=HueTLSFake.bridge_mac,
            binding=asdict(self.model.binding), recovery_directory=str(self.recovery)))
        pendant = light(listed=True)
        pendant["devices"][0] = dict(mac="02:00:00:00:10:01")
        self.files.value["lights"] = [pendant, self.row]
        config = self.files.config()
        owner = v3._controller_owner("hue", config.lights[1].endpoint)
        root = self.files.state / "controllers"
        root.mkdir(mode=0o700)
        directory = root / owner
        directory.mkdir(mode=0o700)
        self.authority = directory / "authority"
        self.authority.write_text(json.dumps(dict(application_key="synthetic-test-only", client_key=TEST_PSK)))
        self.authority.chmod(0o600)
        self.args = argparse.Namespace(config=str(self.files.path), state_directory=str(self.files.state),
            light="area", phase="own-release", operator_confirmed_sync_on=False)

    def run_check(self, **kwargs):
        return check.execute(self.args, environ={}, clock=self.model.clock, wait=self.model.clock.advance,
            transport_factory=lambda *a, **k: self.model, library_loader=lambda: self.library, **kwargs)

    def outcome(self, output, step):
        return [s["outcome"] for s in output["steps"] if s["step"] == step]


class Commissioning(Fixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(patch.stopall)
        patch.object(socket, "socket", side_effect=AssertionError("sockets forbidden")).start()
        patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS forbidden")).start()

    def foreign(self, behavior="preserve"):
        self.args.phase, self.args.operator_confirmed_sync_on = "foreign-active", True
        self.model.external()
        self.model.foreign_start = behavior

    def test_owner_preserved_exactly_one_start_no_dtls_or_light_commands(self):
        self.foreign()
        before = deepcopy(self.model.area()["active_streamer"])
        output, code = self.run_check()
        self.assertEqual((code, output["verdict"]), (0, "passed"))
        self.assertTrue(output["evidence"]["owner_preserved"])
        self.assertEqual(self.outcome(output, "foreign-owner"), ["owner-preserved"])
        self.assertEqual(self.model.actions, ["start"])
        self.assertEqual(self.model.area()["active_streamer"], before)
        self.assertEqual(self.model.commands, [])
        self.assertEqual(self.library.sessions, [])
        reads = [r[3] for r in self.model.http if r[0] == "GET" and r[1] == ROOT]
        self.assertTrue(all(b - a <= 1 for a, b in zip(reads, reads[1:])))
        self.assertLessEqual(reads[-1] - reads[0], 3.5)

    def test_rejected_start_passes_only_when_original_owner_preserved(self):
        self.foreign("reject")
        output, code = self.run_check()
        self.assertEqual(code, 0)
        self.assertEqual(self.outcome(output, "foreign-start"), ["rejected"])
        self.assertEqual(self.outcome(output, "foreign-owner"), ["refused"])
        self.assertEqual(self.model.actions, ["start"])

    def test_steal_immediately_releases_without_frames_handshake_or_stop(self):
        self.foreign("steal")
        releases = []
        original = hue_stream.HueEntertainment.release_if_owned
        def release(stream, area, **kwargs):
            releases.append((self.model.clock().mono, len(self.library.sessions)))
            return original(stream, area, **kwargs)
        with patch.object(hue_stream.HueEntertainment, "release_if_owned", release):
            output, code = self.run_check()
        self.assertEqual((code, output["verdict"]), (1, "failed"))
        self.assertFalse(output["evidence"]["owner_preserved"])
        self.assertEqual(self.outcome(output, "foreign-owner"), ["stolen"])
        self.assertEqual(len(releases), 1)
        self.assertEqual(releases[0][1], 0)
        self.assertEqual(self.model.actions, ["start"])
        self.assertEqual(self.model.commands, [])
        self.assertEqual(output["timings"]["total_seconds"], releases[0][0])

    def test_not_foreign_active_and_missing_confirmation_send_nothing(self):
        for own, confirmed in ((False, True), (True, True), (False, False)):
            with self.subTest(own=own, confirmed=confirmed):
                self.args.phase = "foreign-active"
                self.args.operator_confirmed_sync_on = confirmed
                self.model.area().update(status="active" if own else "inactive")
                if own:
                    self.model.area()["active_streamer"] = dict(rid=IDENTITY, rtype="auth_v1")
                else:
                    self.model.area().pop("active_streamer", None)
                output, code = self.run_check()
                self.assertEqual(code, 2)
                self.assertEqual(output["steps"][-1]["message"],
                    "not-foreign-active" if confirmed else "operator-confirmation-required")
        self.assertEqual(self.model.actions, [])
        self.assertEqual(self.library.sessions, [])

    def test_area_active_refuses_own_session(self):
        self.model.external()
        output, code = self.run_check()
        self.assertEqual(code, 2)
        self.assertEqual(output["steps"][-1]["message"], "area-active")
        self.assertEqual(self.model.actions, [])

    def test_both_release_measurements_end_state_restore_and_rate(self):
        before = deepcopy(self.model.resources["light"])
        output, code = self.run_check()
        self.assertEqual((code, output["verdict"]), (0, "passed"), output)
        self.assertEqual(self.model.actions, ["start", "start"])
        self.assertEqual([lost for lost, at in self.model.ends], [False, True])
        self.assertEqual(output["evidence"]["restore"], "confirmed")
        self.assertEqual(output["evidence"]["end_state"], "changed")
        self.assertGreaterEqual(output["evidence"]["close_to_inactive_seconds"], .75)
        self.assertGreaterEqual(output["evidence"]["lost_session_to_inactive_seconds"], 2.5)
        self.assertTrue(all(s.closed for s in self.library.sessions))
        for session in self.library.sessions:
            times = [at for at, frame in session.frames]
            self.assertTrue(all(b - a >= .05 - 1e-8 for a, b in zip(times, times[1:])))
            self.assertTrue(all(frame.startswith(b"HueStream\x02\x00") for at, frame in session.frames))
        self.assertLessEqual(self.library.sessions[0].frames[-1][0] - self.library.sessions[0].frames[0][0], 3)
        for old, new in zip(before, self.model.resources["light"]):
            self.assertEqual(old["on"], new["on"])
            self.assertEqual(old["dimming"], new["dimming"])
            self.assertEqual(old["color_temperature"], new["color_temperature"])
        self.assertTrue(all(c.fields["dynamics"]["duration"] == 2000 for c in self.model.commands))

    def test_close_and_lost_timeouts_are_bounded_and_do_not_force_stop_or_restore(self):
        for delays, name, starts in (([None], "close_to_inactive_seconds", 1),
                ([.75, None], "lost_session_to_inactive_seconds", 2)):
            with self.subTest(name=name):
                self.model.end_delays = delays
                self.model.ends.clear()
                self.model.idle()
                self.model.actions.clear()
                self.model.commands.clear()
                self.model.clock.now = 0
                output, code = self.run_check()
                self.assertEqual((code, output["verdict"]), (1, "failed"), output)
                self.assertEqual(self.outcome(output, name), ["timeout"])
                self.assertNotIn(name, output["evidence"])
                self.assertEqual(output["evidence"]["restore"], "failed")
                self.assertEqual(self.model.actions, ["start"] * starts)
                self.assertEqual(self.model.commands, [])
                self.assertLess(output["timings"]["total_seconds"], 40)

    def test_restore_failure_and_false_readback_fail(self):
        self.model.fail_restore = True
        output, code = self.run_check()
        self.assertEqual((code, output["evidence"]["restore"]), (1, "failed"))

    def test_acknowledged_restore_requires_readback_confirmation(self):
        original = self.model.request
        def request(method, path, body=None, **kwargs):
            if method == "PUT" and "/light/" in path:
                return hue.ClipReply(200, dict(errors=[], data=[dict(rid=path.rsplit("/", 1)[1], rtype="light")]))
            return original(method, path, body, **kwargs)
        with patch.object(self.model, "request", request):
            output, code = self.run_check()
        self.assertEqual((code, output["evidence"]["restore"]), (1, "failed"))

    def test_initially_off_and_xy_members_restore_all_saved_controls(self):
        member = self.model.resources["light"][0]
        member["on"]["on"] = False
        member["color_temperature"].update(mirek=None, mirek_valid=False)
        output, code = self.run_check()
        self.assertEqual((code, output["evidence"]["restore"]), (0, "confirmed"), output)
        self.assertFalse(member["on"]["on"])
        self.assertEqual(member["dimming"]["brightness"], 60)
        self.assertEqual(member["color"]["xy"], dict(x=.3, y=.3))

    def test_unrestorable_snapshot_refuses_before_mutation(self):
        self.model.resources["light"][0]["color_temperature"].pop("mirek_valid")
        output, code = self.run_check()
        self.assertEqual((code, output["steps"][-1]["message"]), (2, "snapshot-not-restorable"))
        self.assertEqual(self.model.actions, [])
        self.assertEqual(self.model.commands, [])

    def test_signal_closes_polls_and_restores_with_signal_exit(self):
        stop = threading.Event()
        connect = self.library.connect
        def interrupted(*args, **kwargs):
            session = connect(*args, **kwargs)
            write = session.write
            def signal_after_frame(*a, **k):
                write(*a, **k)
                stop.signal = signal.SIGTERM
            session.write = signal_after_frame
            return session
        with patch.object(self.library, "connect", interrupted):
            output, code = self.run_check(stop=stop)
        self.assertEqual(code, 128 + signal.SIGTERM)
        self.assertEqual(output["verdict"], "failed")
        self.assertEqual(output["evidence"]["restore"], "confirmed")
        self.assertEqual(self.model.actions, ["start"])
        self.assertTrue(self.library.sessions[0].closed)

    def test_lost_or_changed_foreign_owner_is_failed_without_dtls(self):
        for scenario in ("inactive", "other", "read-failure", "bad-ack"):
            with self.subTest(scenario=scenario):
                self.foreign()
                original = self.model.request
                def request(method, path, body=None, **kwargs):
                    result = original(method, path, body, **kwargs)
                    if method == "PUT" and path.startswith(ROOT + "/"):
                        if scenario == "inactive":
                            self.model.idle()
                        elif scenario == "other":
                            self.model.area()["active_streamer"] = ref("auth_v1", 702)
                        elif scenario == "bad-ack":
                            return hue.ClipReply(204, None)
                    if scenario == "read-failure" and method == "GET" and path == ROOT and self.model.actions:
                        raise hue.AdapterError("device-unreachable")
                    return result
                self.model.actions.clear()
                with patch.object(self.model, "request", request):
                    output, code = self.run_check()
                self.assertEqual((code, output["verdict"]), (1, "failed"))
                self.assertEqual(self.model.actions, ["start"])
                self.assertEqual(self.library.sessions, [])
                self.assertEqual(self.model.commands, [])

    def test_unknown_owner_and_live_binding_mismatch_refuse_before_start(self):
        self.foreign()
        self.model.area()["active_streamer"] = dict(rid="private-malformed-owner", rtype="auth_v1")
        output, code = self.run_check()
        self.assertEqual((code, output["steps"][-1]["message"]), (2, "ownership-unknown"))
        self.assertNotIn("private-malformed-owner", repr(output))
        self.model.external()
        self.model.area()["channels"][0]["channel_id"] = 255
        output, code = self.run_check()
        self.assertEqual((code, output["steps"][-1]["message"]), (2, "binding-mismatch"))
        self.assertEqual(self.model.actions, [])

    def test_foreign_takeover_during_release_never_receives_restore(self):
        original = self.model.end
        def end(lost):
            original(lost)
            self.model.external()
        with patch.object(self.model, "end", end):
            output, code = self.run_check()
        self.assertEqual((code, output["evidence"]["restore"]), (1, "failed"))
        self.assertEqual(self.model.commands, [])
        self.assertEqual(self.model.actions, ["start"])

    def test_foreign_overlap_during_restore_uses_per_command_fences(self):
        original = self.model.request
        def request(method, path, body=None, **kwargs):
            result = original(method, path, body, **kwargs)
            if method == "PUT" and "/light/" in path:
                self.model.external(2)
            return result
        with patch.object(self.model, "request", request):
            output, code = self.run_check()
        self.assertEqual((code, output["evidence"]["restore"]), (1, "failed"))
        self.assertEqual(len(self.model.commands), 1)
        self.assertEqual(self.model.actions, ["start", "start"])

    def test_all_requires_inactive_before_own_phase(self):
        self.foreign()
        self.args.phase = "all"
        output, code = self.run_check()
        self.assertEqual(code, 1)
        self.assertEqual(output["steps"][-1]["message"], "area-active")
        self.assertEqual(self.model.actions, ["start"])
        self.assertEqual(self.library.sessions, [])

    def test_end_state_restored_and_off(self):
        self.model.end_state = "restored"
        output, code = self.run_check()
        self.assertEqual((code, output["evidence"]["end_state"]), (0, "restored"))
        self.model.end_state = "off"
        self.model.ends.clear()
        output, code = self.run_check()
        self.assertEqual((code, output["evidence"]["end_state"]), (0, "off"), output)

    def test_lock_held_unpaired_unbound_and_codec_refusals(self):
        with open(self.files.state / "runtime.lock", "w") as lock:
            Path(lock.name).chmod(0o600)
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            output, code = self.run_check()
            self.assertEqual((code, output["steps"][-1]["message"]), (2, "v3-runtime-must-be-off"))
        self.library = None
        output, code = self.run_check()
        self.assertEqual((code, output["steps"][-1]["message"]), (2, "codec-unavailable"))
        self.authority.unlink()  # only this fixture's synthetic authority
        output, code = self.run_check()
        self.assertEqual((code, output["steps"][-1]["message"]), (2, "not-paired"))
        self.row["options"].pop("binding")
        self.files.write()
        output, code = self.run_check()
        self.assertEqual((code, output["steps"][-1]["message"]), (2, "not-bound"))
        self.assertEqual(self.model.http, [])

    def test_over_20_channels_in_binding_and_live_area(self):
        binding = self.row["options"]["binding"]
        binding["channels"] = [(i, i) for i in range(21)]
        self.files.write()
        output, code = self.run_check()
        self.assertEqual((code, output["steps"][-1]["message"]), (2, "too-many-channels"))
        self.assertEqual(self.model.http, [])
        self.row["options"]["binding"] = asdict(self.model.binding)
        self.files.write()
        channel = self.model.area()["channels"][0]
        self.model.area()["channels"] = [dict(deepcopy(channel), channel_id=i) for i in range(21)]
        output, code = self.run_check()
        self.assertEqual((code, output["steps"][-1]["message"]), (2, "too-many-channels"))
        self.assertEqual(self.model.actions, [])

    def test_custody_and_configuration_labels_are_value_free(self):
        self.files.path.chmod(0o644)
        output, code = self.run_check()
        self.assertEqual(code, 2)
        self.assertIn("stage=config-file light=- field=FARBSPIEL_V3_CONFIG_FILE check=mode", output["steps"][-1]["message"])
        self.assertNotIn(str(self.files.path), json.dumps(output))
        self.files.path.chmod(0o600)
        self.authority.chmod(0o644)
        output, code = self.run_check()
        self.assertEqual(code, 2)
        self.assertEqual(self.model.http, [])

    def test_cli_one_json_line_silences_logs_and_private_exceptions(self):
        self.foreign()
        execute = check.execute
        def run(args, **kwargs):
            logging.getLogger(hue.__name__).warning("synthetic-private-warning")
            logging.getLogger(hue_stream.__name__).warning("synthetic-private-warning")
            return execute(args, environ={}, clock=self.model.clock, wait=self.model.clock.advance,
                transport_factory=lambda *a, **k: self.model, library_loader=lambda: self.library, **kwargs)
        out, err = io.StringIO(), io.StringIO()
        with patch.object(check, "execute", run), redirect_stdout(out), redirect_stderr(err):
            code = check.main(["--config", self.args.config, "--light", "area", "--state-directory",
                self.args.state_directory, "--phase", "foreign-active", "--operator-confirmed-sync-on"])
        self.assertEqual(code, 0)
        self.assertEqual(len(out.getvalue().splitlines()), 1)
        self.assertEqual(err.getvalue(), "")
        for private in (str(self.files.root), TEST_PSK, IDENTITY, self.model.binding.area,
                        "127.0.0.1", "synthetic-private", "application_key", "client_key"):
            self.assertNotIn(private, out.getvalue())
        with patch.object(self.model, "request", side_effect=RuntimeError("synthetic-private-exception")):
            output, code = self.run_check()
        self.assertEqual(code, 2)
        self.assertNotIn("synthetic-private", repr(output))

    def test_invalid_args_and_wrapper_from_any_directory(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(check.main(["--light", "synthetic-private-arg"]), 2)
        self.assertEqual(json.loads(out.getvalue())["verdict"], "refused")
        self.assertNotIn("synthetic-private", out.getvalue())
        self.assertEqual(err.getvalue(), "")
        script = Path(__file__).resolve().parents[1] / "scripts/hue-stream-commissioning-check.py"
        result = subprocess.run([sys.executable, "-B", str(script), "--help"], cwd=self.files.root,
                                capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0)
        self.assertIn(b"--operator-confirmed-sync-on", result.stdout)
        self.assertEqual(result.stderr, b"")


class Loopback(Fixture, unittest.TestCase):
    def test_real_codec_frames_close_notify_and_loss_suppresses_shutdown(self):
        library = hue_dtls.OpenSSL.load()
        if library is None:
            self.skipTest("OpenSSL 3 unavailable")
        original_socket = socket.socket
        class LoopbackSocket(original_socket):
            def connect(self, address):
                if address[0] != "127.0.0.1":
                    raise AssertionError("non-loopback socket forbidden")
                return super().connect(address)
            def bind(self, address):
                if address[0] != "127.0.0.1":
                    raise AssertionError("non-loopback bind forbidden")
                return super().bind(address)
        # A fresh s_server per connection; it is a DTLS oracle, not a model of
        # Hue ownership or firmware release timing (which remains synthetic).
        sessions = []
        class RealLibrary:
            def connect(inner, *args, **kwargs):
                server = dtls_server(self)
                process, port = server.__enter__()
                self.addCleanup(server.__exit__, None, None, None)
                args = (args[0], port, *args[2:])
                client = library.connect(*args, **kwargs)
                original_write, original_close, original_shutdown = client.write, client.close, library.SSL_shutdown
                frames, notifications = [], []
                class Proxy:
                    def __getattr__(inner, name):
                        return getattr(library, name)
                    def SSL_shutdown(inner, ssl):
                        notifications.append(True)
                        return original_shutdown(ssl)
                client._lib = Proxy()
                def write(frame, **kw):
                    original_write(frame, **kw)
                    frames.append(frame)
                def close():
                    if client._ssl is not None:
                        receive(self, process, b"".join(frames))
                        original_close()
                        self.model.end(not notifications)
                client.write, client.close = write, close
                sessions.append((frames, notifications))
                return client
        self.library = RealLibrary()
        with patch.object(socket, "socket", LoopbackSocket), \
                patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS forbidden")):
            output, code = self.run_check()
        self.assertEqual((code, output["verdict"]), (0, "passed"), output)
        self.assertEqual(len(sessions), 2)
        self.assertTrue(all(frames for frames, notifications in sessions))
        self.assertEqual([len(notifications) for frames, notifications in sessions], [1, 0])
        self.assertEqual([lost for lost, at in self.model.ends], [False, True])


if __name__ == "__main__":
    unittest.main()
