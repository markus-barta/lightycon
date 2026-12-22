"""Attended one-shot against synthetic CLIP and loopback DTLS only."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import asdict
import fcntl
from http.client import RemoteDisconnected
import io
import json
import logging
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from service import hue_binding_readout, hue_stream_check as check, v3_runtime as v3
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


class QuantisingBridge(Bridge):
    """Native readbacks drift from writes; acknowledgements remain truthful."""

    def __init__(self):
        super().__init__()
        for index, row in enumerate(self.resources["light"]):
            if index != 1:
                row["color"]["xy"] = dict(x=.4059, y=.3342)
                row["color_temperature"].update(mirek=None, mirek_valid=False)

    def request(self, method, path, body=None, **kwargs):
        result = super().request(method, path, body, **kwargs)
        if method == "PUT" and "/light/" in path:
            row = next(r for r in self.resources["light"] if r["id"] == path.rsplit("/", 1)[1])
            if "dimming" in body:
                row["dimming"]["brightness"] = round(body["dimming"]["brightness"] * 254 / 100) * 100 / 254
            if "color" in body:
                xy = body["color"]["xy"]
                row["color"]["xy"] = dict(x=min(.408, round(xy["x"], 2)), y=round(xy["y"], 2))
            if "color_temperature" in body:
                row["color_temperature"]["mirek"] = round(body["color_temperature"]["mirek"] / 4) * 4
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
            light="area", phase="own-release", operator_confirmed_sync_on=False, candidate=None, seconds=4,
            item=None, hold=120)

    def identify(self, *, seconds=.5, binding=None):
        candidate = self.files.root / "binding-candidates.json"
        candidate.write_text(json.dumps(dict(bindings=[binding or self.row["options"]["binding"]])))
        candidate.chmod(0o600)
        self.args.phase, self.args.candidate, self.args.seconds = "identify", str(candidate), seconds
        return candidate

    def run_check(self, **kwargs):
        options = dict(environ={}, clock=self.model.clock, wait=self.model.clock.advance,
            transport_factory=lambda *a, **k: self.model, library_loader=lambda: self.library)
        options.update(kwargs)
        return check.execute(self.args, **options)

    def outcome(self, output, step):
        return [s["outcome"] for s in output["steps"] if s["step"] == step]


class ReplyEvidence(unittest.TestCase):
    def project(self, body):
        return check.start_reply(hue.ClipReply(200, body), "synthetic-area", ())

    def test_hostile_keys_and_descriptions_are_masked(self):
        private = ("fd00::abcd:1", "[fe80::2:3]", "2001:db8::1",
            "02:00:00:00:10:01", "02-00-00-00-10-01",
            "aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1eF3hJ5kL7n",
            "bridge.example.invalid", "somebody@example.invalid")
        evidence = self.project(dict(errors=[dict(description="denied " + " ".join(private))],
            **{value: None for value in (*private, "UpperCase", "1key", "a" * 33)}))
        rendered = json.dumps(evidence)
        for value in private:
            self.assertNotIn(value, rendered)
        self.assertEqual(evidence["error_descriptions"], ["denied " + " ".join(["<x>"] * len(private))])
        self.assertEqual([entry["key"] for entry in evidence["body_key_tree"]["keys"]],
            ["errors"] + ["<x>"] * (len(private) + 3))
        keys = self.project({"safe_key": None, "_field2": False, "a" * 32: 1})
        self.assertEqual([entry["key"] for entry in keys["body_key_tree"]["keys"]],
            ["safe_key", "_field2", "<x>"])

    def test_identifier_shaped_keys_and_rtypes_are_masked(self):
        secret = "synthetic-authority-abcdefghijklmnopqrstuvwxyz"
        keys = ("ecb5fafffe0a1b2c", "a028d66426293e821ecfd9ef1a0731df",
            "bridge_ecb5fafffe0a1b2c", "x020000aabbcc", "abcdef012345", secret[:31],
            "field_1234", "field_AbCdEf", "g" * 12, "g_" * 12 + "g")
        body = {key: None for key in keys}
        body["data"] = [dict(rtype=key) for key in (*keys, "light", "auth_v1")]
        evidence = check.start_reply(hue.ClipReply(200, body), "synthetic-area", (secret,))
        self.assertEqual([entry["key"] for entry in evidence["body_key_tree"]["keys"]],
            ["<x>"] * len(keys) + ["data"])
        self.assertEqual([entry["rtype"] for entry in evidence["data"]], ["<x>"] * 8)
        # These are protocol-shaped boundaries, without hex/digit/long runs.
        safe = ("g" * 11, "g_" * 12, "entertainment_configuration")
        evidence = self.project({key: None for key in safe})
        self.assertEqual([entry["key"] for entry in evidence["body_key_tree"]["keys"]],
            list(safe[:2]) + ["<x>"])
        # Even the fixed rtype vocabulary must pass the hex/digit filter.
        with patch.object(check, "_REPLY_RTYPES", check._REPLY_RTYPES | {"abcdef", "field_1234"}):
            evidence = self.project(dict(data=[dict(rtype=value) for value in
                ("abcdef", "field_1234", "light", "auth_v1", "entertainment_configuration")]))
        self.assertEqual([entry["rtype"] for entry in evidence["data"]],
            ["<x>", "<x>", "light", "auth_v1", "entertainment_configuration"])

    def test_quoted_names_and_names_after_markers_are_masked(self):
        descriptions = ('denied "Kitchen TV of Somebody"', "denied 'Kitchen TV of Somebody'",
            "denied “Kitchen TV of Somebody”", "Kitchen TV of Somebody",
            "Kitchen TV for Somebody", "Kitchen TV named Somebody", 'denied "Kitchen TV')
        evidence = self.project(dict(errors=[dict(description=value) for value in descriptions]))
        self.assertEqual(evidence["error_descriptions"], ["denied <x>"] * 3 +
            ["Kitchen TV of <x>", "Kitchen TV for <x>", "Kitchen TV named <x>", "denied <x>"])
        self.assertNotIn("Somebody", json.dumps(evidence))

    def test_gate_quote_name_markers_and_possessives_are_masked(self):
        for opening, closing in (("(", ")"), ("[", "]"), ("«", "»"), ("`", "`"),
                ("“", "”"), ("‘", "’"), ("”", "”"), ("’", "’")):
            for suffix in (closing + " busy", ""):
                with self.subTest(opening=opening, suffix=suffix):
                    evidence = self.project(dict(errors=[dict(description=
                        "device " + opening + "Somebody Phone" + suffix)]))
                    self.assertEqual(evidence["error_descriptions"],
                        ["device <x>" + (" busy" if suffix else "")])
        for marker in ("of", "for", "named", "by", "von", "from", "OF"):
            for space in (" ", "\u00a0", "\n"):
                with self.subTest(marker=marker, space=space):
                    evidence = self.project(dict(errors=[dict(description=
                        "device " + marker + space + "Somebody Else\nstill private")]))
                    self.assertEqual(evidence["error_descriptions"], ["device " + marker + space + "<x>"])
        for description in ("Somebody's iPhone", "Somebody’s iPhone", "device Somebody'S iPhone",
                "owned by Somebody's iPhone"):
            with self.subTest(description=description):
                self.assertEqual(self.project(dict(errors=[dict(description=description)]))
                    ["error_descriptions"], ["<x>"])

    def test_masking_eight_maximum_descriptions_takes_under_fifty_ms(self):
        # Gate ReDoS probes: no unbounded email/address pattern may rescan a token.
        descriptions = ("." * 4096, "+" * 4096, ".a" * 2048, ":" * 4096, "a:" * 2048,
            "%a" * 2048, "-" * 4096, "é." * 2048, "é" * 4096, ".+" * 2048,
            "[" + "a:" * 2047)
        for description in descriptions:
            with self.subTest(prefix=description[:8]):
                body = dict(errors=[dict(description=description)] * 8, data=[])
                started = time.perf_counter()
                evidence = self.project(body)
                elapsed = time.perf_counter() - started
                self.assertLess(elapsed, .05)
                self.assertLess(len(json.dumps(evidence).encode()), 4096)
                self.assertTrue(all(len(value) <= 160 for value in evidence["error_descriptions"]))

    def test_large_wide_and_thousand_deep_replies_have_bounded_evidence(self):
        nested = "private scalar"
        for _ in range(1000):
            nested = dict(child=nested)
        data = [dict(rid="synthetic-area", rtype="entertainment_configuration")] * 10000
        cases = (
            dict(payload="x" * (600 * 1024), errors=[dict(description="denied " * 100)] * 10000, data=data),
            nested,
            {"key_" + str(i): None for i in range(10000)},
            dict(errors=[dict(description="\u2603 " * 100)] * 8, data=data),
            dict(errors=[dict(description="aB-" * (200 * 1024))]),
            dict(errors=[dict(description="." * (600 * 1024))]),
            [nested] * 10000,
        )
        for body in cases:
            with self.subTest(kind=type(body).__name__):
                evidence = self.project(body)
                evidence.update(budget_seconds=1, elapsed_seconds=1, outcome="unclassified-reply",
                    exception="AdapterError")
                self.assertLess(len(json.dumps(evidence).encode()), 4096)
                self.assertLessEqual(len(evidence["error_descriptions"]), 8)
                self.assertTrue(all(len(value) <= 160 for value in evidence["error_descriptions"]))
                self.assertLessEqual(len(evidence["data"]), 8)
                self.assertIs(type(evidence["truncated"]), bool)
                pending, count = [(evidence["body_key_tree"], 0)], 0
                while pending:
                    node, depth = pending.pop()
                    count += 1
                    self.assertLessEqual(depth, 6)
                    if node["type"] == "object":
                        pending.extend((entry["value"], depth + 1) for entry in node["keys"])
                    if node["type"] == "array":
                        self.assertEqual(set(node), {"type", "length"})
                self.assertLessEqual(count, 64)
                if isinstance(body, dict):
                    self.assertTrue(evidence["truncated"])
        self.assertFalse(self.project(dict(errors=[], data=[]))["truncated"])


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

    def test_start_reply_shapes_are_value_free_and_keep_production_classification(self):
        area = self.model.binding.area
        data = dict(rid=area, rtype="entertainment_configuration")
        exact = dict(errors=[], data=[data])
        description = (f"denied {area} abcDEF1234 192.0.2.77 12345 "
            "synthetic-test-only")
        cases = (
            ("exact", hue.ClipReply(200, exact), "accepted", None),
            ("extra-top", hue.ClipReply(200, dict(exact, extra=dict(
                nested=[True, None, 17, "private-value-only"]))), "accepted", None),
            ("extra-data", hue.ClipReply(200, dict(errors=[], data=[dict(data,
                extra="private-value-only")])), "unclassified-reply", "AdapterError"),
            ("multi-status", hue.ClipReply(207, dict(errors=[], data=[dict(data, status=200)],
                responses=[dict(status=200, body=exact)])), "unclassified-reply", "AdapterError"),
            ("error", hue.ClipReply(403, dict(errors=[dict(description=description)], data=[],
                **{f"/resource/{area}": dict(application_id=IDENTITY)})), "rejected", None),
            # HueHTTPS discards a non-JSON wire body, returning None unchanged.
            ("non-json", hue.ClipReply(502, None), "unclassified-reply", "AdapterError"),
            ("timeout", TimeoutError("private-value-only"), "no-reply", "TimeoutError"),
            ("sent-no-reply", hue.AdapterError("ambiguous-command"), "no-reply", "AdapterError"),
            ("bad-rtype", hue.ClipReply(200, dict(errors=[], data=[dict(data,
                rtype=dict(private="private-value-only"))])), "unclassified-reply", "AdapterError"),
        )
        for name, response, outcome, exception in cases:
            with self.subTest(shape=name):
                def reply(*args, **kwargs):
                    if isinstance(response, Exception):
                        raise response
                    return deepcopy(response)
                # Exercise the unchanged classifier independently of capture.
                production = SimpleNamespace(admitted=True, _request=reply)
                try:
                    accepted = hue_stream.HueEntertainment._start(production, area, None)
                except Exception as error:
                    self.assertEqual(type(error).__name__, exception)
                    if isinstance(error, hue.AdapterError):
                        self.assertEqual(error.word, "ambiguous-command")
                else:
                    self.assertIsNone(exception)
                    self.assertEqual(accepted, outcome == "accepted")
                self.foreign()
                self.model.actions.clear()
                original = self.model.request
                def request(method, path, body=None, **kwargs):
                    result = original(method, path, body, **kwargs)
                    if method == "PUT" and path.startswith(ROOT + "/"):
                        self.model.clock.advance(.125)
                        return reply()
                    return result
                with patch.object(self.model, "request", request):
                    output, code = self.run_check()
                self.assertEqual(self.outcome(output, "foreign-start"), [outcome])
                self.assertEqual(code, 0 if outcome in ("accepted", "rejected") else 1)
                evidence, = output["evidence"]["start_reply"]
                self.assertEqual(evidence["outcome"], outcome)
                self.assertEqual(evidence.get("exception"), exception)
                self.assertEqual(evidence["budget_seconds"], 1)
                # The ordinary REST pacing adds .125 before the .125 reply.
                self.assertEqual(evidence["elapsed_seconds"], .25)
                self.assertEqual(self.model.actions, ["start"])
                self.assertEqual(self.library.sessions, [])
                self.assertEqual(self.model.commands, [])
                if isinstance(response, Exception):
                    self.assertNotIn("http_status", evidence)
                    self.assertNotIn("body_key_tree", evidence)
                else:
                    self.assertEqual(evidence["http_status"], response.status)
                    self.assertIn("body_key_tree", evidence)
                if name == "exact":
                    self.assertEqual(evidence["body_key_tree"], dict(type="object", keys=[
                        dict(key="errors", value=dict(type="array", length=0)),
                        dict(key="data", value=dict(type="array", length=1))]))
                    self.assertEqual(evidence["data"], [dict(
                        rtype="entertainment_configuration", rid_matches_area=True)])
                if name == "error":
                    self.assertEqual(evidence["error_descriptions"], ["denied <x> <x> <x> <x> <x>"])
                if name == "non-json":
                    self.assertEqual(evidence["body_key_tree"], dict(type="null"))
                rendered = json.dumps(output)
                for private in (area, IDENTITY, self.model.area()["active_streamer"]["rid"],
                        "abcDEF1234", "192.0.2.77", "12345", "synthetic-test-only", TEST_PSK,
                        "private-value-only", '"rid":'):
                    self.assertNotIn(private, rendered)

    def test_unclassified_start_with_flaky_reads_preserves_honest_owner_evidence(self):
        for readable in ("some", "only-after", "none"):
            with self.subTest(readable=readable):
                self.foreign()
                self.model.actions.clear()
                original, reads, started = self.model.request, [], []
                def request(method, path, body=None, **kwargs):
                    if method == "GET" and path == ROOT and started:
                        reads.append(self.model.clock().mono)
                        if readable == "none" or (readable == "some" and len(reads) % 2
                                or readable == "only-after" and reads[-1] < started[0] + 3):
                            raise hue.AdapterError("device-unreachable")
                    result = original(method, path, body, **kwargs)
                    if method == "PUT" and path.startswith(ROOT + "/"):
                        started.append(self.model.clock().mono)
                        return hue.ClipReply(204, None)
                    return result
                with patch.object(self.model, "request", request):
                    output, code = self.run_check()
                evidence = output["evidence"]
                self.assertEqual((code, output["verdict"]), (1, "failed"))
                self.assertEqual(output["steps"][-1]["message"], "start-unconfirmed" if readable == "none"
                    else "foreign-preserved-start-unclassified")
                self.assertIs(evidence["owner_preserved"], None if readable == "none" else True)
                self.assertEqual(evidence["readable_samples"], 0 if readable == "none" else
                    1 if readable == "only-after" else 3)
                self.assertGreater(evidence["observation_read_errors"], 0)
                self.assertEqual(self.outcome(output, "foreign-start"), ["unclassified-reply"])
                self.assertEqual(evidence["start_reply"][0]["exception"], "AdapterError")
                self.assertEqual(reads[-1], started[0] + 3)
                self.assertEqual(self.model.actions, ["start"])
                self.assertEqual(self.library.sessions, [])
                self.assertEqual(self.model.commands, [])

    def test_positive_foreign_owner_change_remains_failure_after_owner_returns(self):
        self.foreign()
        original, reads = self.model.request, []
        def request(method, path, body=None, **kwargs):
            if method == "GET" and path == ROOT and self.model.actions:
                reads.append(self.model.clock().mono)
                if len(reads) == 1:
                    self.model.area()["active_streamer"] = ref("auth_v1", 702)
                else:
                    self.model.external()
            return original(method, path, body, **kwargs)
        with patch.object(self.model, "request", request):
            output, code = self.run_check()
        self.assertEqual((code, output["steps"][-1]["message"]), (1, "owner-not-preserved"))
        self.assertFalse(output["evidence"]["owner_preserved"])
        self.assertGreater(output["evidence"]["readable_samples"], 1)
        self.assertEqual(self.library.sessions, [])
        self.assertEqual(self.model.commands, [])

    def test_gate_probe_successful_read_anomalies_remain_failure_after_recovery(self):
        # Gate round 1 probe: read 2 is anomalous, read 3 restores the owner.
        for kind in ("malformed-owner", "rtype-device", "inactive-with-owner", "status-weird",
                "binding-mismatch", "channel-count-mismatch", "empty-channels", "null-channels",
                "object-channels", "malformed-channel", "missing-channel-id", "empty-members",
                "duplicate-channel-id", "malformed-member", "malformed-service", "owner-other-uuid"):
            with self.subTest(kind=kind):
                self.foreign()
                self.model.actions.clear()
                baseline = deepcopy(self.model.area())
                original, reads = self.model.request, []
                def request(method, path, body=None, **kwargs):
                    if method == "GET" and path == ROOT and self.model.actions:
                        reads.append(1)
                        area = self.model.area()
                        if len(reads) == 2:
                            if kind == "malformed-owner":
                                area["active_streamer"] = dict(rid="not-a-uuid", rtype="auth_v1")
                            elif kind == "rtype-device":
                                area["active_streamer"]["rtype"] = "device"
                            elif kind == "inactive-with-owner":
                                area["status"] = "inactive"
                            elif kind == "status-weird":
                                area["status"] = "starting"
                            elif kind == "binding-mismatch":
                                area["channels"][0]["channel_id"] = 255
                            elif kind == "channel-count-mismatch":
                                area["channels"].pop()
                            elif kind == "empty-channels":
                                area["channels"] = []
                            elif kind == "null-channels":
                                area["channels"] = None
                            elif kind == "object-channels":
                                area["channels"] = {}
                            elif kind == "malformed-channel":
                                area["channels"] = [None]
                            elif kind == "missing-channel-id":
                                area["channels"][0].pop("channel_id")
                            elif kind == "empty-members":
                                area["channels"][0]["members"] = []
                            elif kind == "duplicate-channel-id":
                                area["channels"][1]["channel_id"] = area["channels"][0]["channel_id"]
                            elif kind == "malformed-member":
                                area["channels"][0]["members"] = [None]
                            elif kind == "malformed-service":
                                area["channels"][0]["members"][0]["service"] = None
                            elif kind == "owner-other-uuid":
                                area["active_streamer"]["rid"] = "0f0e0d0c-0b0a-4908-8706-050403020100"
                        elif len(reads) == 3:
                            area.clear()
                            area.update(deepcopy(baseline))
                    return original(method, path, body, **kwargs)
                with patch.object(self.model, "request", request):
                    output, code = self.run_check()
                evidence = output["evidence"]
                self.assertEqual((code, output["steps"][-1]["message"]), (1, "owner-not-preserved"))
                self.assertIs(evidence["owner_preserved"], False)
                self.assertEqual(evidence["observation_read_errors"], 0)
                self.assertGreater(evidence["readable_samples"], 2)
                self.assertEqual(self.model.area(), baseline)
                self.assertEqual(self.model.actions, ["start"])
                self.assertEqual(self.library.sessions, [])
                self.assertEqual(self.model.commands, [])

    def test_foreign_transport_read_failures_are_uncertain_but_programming_errors_propagate(self):
        for error in (hue.AdapterError("device-unreachable"), hue_stream.StreamRefusal("deadline-exceeded"),
                hue.AdapterError("bad-request"), TimeoutError(), OSError(), RemoteDisconnected(),
                ValueError("synthetic bug")):
            with self.subTest(error=type(error).__name__):
                self.foreign()
                self.model.actions.clear()
                original = check.Check.areas
                def areas(instance, deadline=None):
                    if self.model.actions:
                        raise error
                    return original(instance, deadline)
                with patch.object(check.Check, "areas", areas):
                    output, code = self.run_check()
                self.assertEqual(code, 1)
                self.assertEqual(output["steps"][-1]["message"], "operation-failed"
                    if isinstance(error, ValueError) else "start-unconfirmed")
                if not isinstance(error, ValueError):
                    self.assertIsNone(output["evidence"]["owner_preserved"])
                    self.assertGreater(output["evidence"]["observation_read_errors"], 0)

    def test_start_replies_rejected_by_production_validation_are_invalid_not_missing(self):
        exact = dict(errors=[], data=[dict(rid=self.model.binding.area,
            rtype="entertainment_configuration")])
        responses = (hue.ClipReply(99, exact), hue.ClipReply(600, exact), hue.ClipReply("200", exact),
            hue.ClipReply(True, exact), hue.ClipReply(200, dict(exact, blob="x" * (1024 * 1024 + 1))), None)
        for foreign in (True, False):
            for response in responses:
                with self.subTest(foreign=foreign, status=getattr(response, "status", None)):
                    Fixture.setUp(self)  # fresh journal; keep real quarantine checks enabled
                    if foreign:
                        self.foreign()
                    else:
                        self.model.end_state = "restored"
                    self.model.actions.clear()
                    original = self.model.request
                    def request(method, path, body=None, **kwargs):
                        result = original(method, path, body, **kwargs)
                        if method == "PUT" and path.startswith(ROOT + "/"):
                            if not foreign:
                                self.model.release_at = self.model.clock().mono + 2.5
                            return response
                        return result
                    with patch.object(self.model, "request", request):
                        output, code = self.run_check()
                    self.assertEqual((code, output["steps"][-1]["message"]),
                        (1, "foreign-preserved-start-invalid-reply" if foreign else "start-invalid-reply"))
                    evidence, = output["evidence"]["start_reply"]
                    self.assertEqual(evidence["outcome"], "invalid-reply")
                    self.assertEqual(evidence["exception"], "AdapterError")
                    self.assertEqual(evidence["budget_seconds"], 1)
                    if isinstance(response, hue.ClipReply) and type(response.status) is int:
                        self.assertEqual(evidence["http_status"], response.status)
                    else:
                        self.assertNotIn("http_status", evidence)
                    self.assertLess(len(json.dumps(evidence).encode()), 4096)
                    if foreign:
                        self.assertIs(output["evidence"]["owner_preserved"], True)
                    else:
                        self.assertTrue(output["evidence"]["own_active_observed"])
                        self.assertEqual(output["evidence"]["restore"], "confirmed")
                    self.assertEqual(self.model.actions, ["start"])
                    self.assertEqual(self.library.sessions, [])
                    self.assertEqual(self.model.commands, [])

    def test_malformed_area_is_a_check_finding_only_in_the_checks_own_read(self):
        # OPS-1023: adapter calls keep the production refusal word.
        bridge = check._CheckBridge(self.model, clock=self.model.clock, wait=self.model.clock.advance)
        self.addCleanup(bridge.close)
        own = SimpleNamespace(clock=self.model.clock, adapter=SimpleNamespace(
            bridge=bridge, binding=self.model.binding), observe_own=lambda area: None)
        self.assertEqual(check.Check.areas(own)["id"], self.model.binding.area)
        self.model.area()["channels"] = [None]
        self.model.clock.advance(1)
        with self.assertRaises(hue.AdapterError) as failure:
            bridge._read_areas(self.model.clock().mono + 1)
        self.assertEqual(failure.exception.word, "bad-request")
        self.model.clock.advance(1)
        with self.assertRaises(check.Refused) as refused:
            check.Check.areas(own)
        self.assertEqual(refused.exception.args, ("binding-mismatch",))
        # No parsed collection: an unreadable bridge is never a binding finding.
        self.model.clock.advance(1)
        with patch.object(self.model, "request", side_effect=hue.AdapterError("bad-request")):
            with self.assertRaises(hue.AdapterError):
                check.Check.areas(own)

    def test_foreign_sent_start_without_reply_fails_with_preserved_owner(self):
        self.foreign()
        original = self.model.request
        def request(method, path, body=None, **kwargs):
            result = original(method, path, body, **kwargs)
            if method == "PUT" and path.startswith(ROOT + "/"):
                raise hue.AdapterError("ambiguous-command")
            return result
        with patch.object(self.model, "request", request):
            output, code = self.run_check()
        self.assertEqual((code, output["steps"][-1]["message"]), (1, "foreign-preserved-start-no-reply"))
        self.assertIs(output["evidence"]["owner_preserved"], True)
        evidence, = output["evidence"]["start_reply"]
        self.assertEqual((evidence["outcome"], evidence["budget_seconds"]), ("no-reply", 1))
        self.assertNotIn("http_status", evidence)
        self.assertEqual(self.model.actions, ["start"])
        self.assertEqual(self.library.sessions, [])
        self.assertEqual(self.model.commands, [])

    def test_own_sent_start_without_reply_observes_inactive_and_restores_without_retry(self):
        self.model.end_state = "restored"
        original = self.model.request
        def request(method, path, body=None, **kwargs):
            result = original(method, path, body, **kwargs)
            if method == "PUT" and path.startswith(ROOT + "/"):
                self.model.release_at = self.model.clock().mono + 2.5
                raise hue.AdapterError("ambiguous-command")
            return result
        with patch.object(self.model, "request", request):
            output, code = self.run_check()
        self.assertEqual((code, output["steps"][-1]["message"]), (1, "start-no-reply"))
        self.assertEqual(self.outcome(output, "start"), ["no-reply"])
        self.assertTrue(output["evidence"]["own_active_observed"])
        self.assertEqual(output["evidence"]["restore"], "confirmed")
        self.assertEqual(output["timings"]["cleanup_to_inactive_seconds"], 2.5)
        evidence, = output["evidence"]["start_reply"]
        self.assertEqual(evidence["outcome"], "no-reply")
        self.assertEqual(evidence["budget_seconds"], 1)
        self.assertNotIn("http_status", evidence)
        self.assertEqual(self.model.actions, ["start"])
        self.assertEqual(self.library.sessions, [])
        self.assertEqual(self.model.commands, [])

    def own_unclassified(self, active):
        self.model.end_state = "restored"
        original = self.model.request
        def request(method, path, body=None, **kwargs):
            result = original(method, path, body, **kwargs)
            if method == "PUT" and path.startswith(ROOT + "/"):
                self.model.release_at = self.model.clock().mono + (2.5 if active else 0)
                return hue.ClipReply(200, dict(errors=[], data=[dict(
                    rid=self.model.binding.area, rtype="entertainment_configuration", extra=True)]))
            return result
        with patch.object(self.model, "request", request):
            output, code = self.run_check()
        self.assertEqual((code, output["steps"][-1]["message"]), (1, "start-unclassified"), output)
        self.assertEqual(self.outcome(output, "start"), ["unclassified-reply"])
        # Even an already-inactive read waits for the ordinary REST slot.
        self.assertEqual(output["timings"]["cleanup_to_inactive_seconds"], 2.5 if active else .125)
        self.assertIs(output["evidence"]["own_active_observed"], active)
        self.assertEqual(output["evidence"]["restore"], "confirmed")
        evidence, = output["evidence"]["start_reply"]
        self.assertEqual((evidence["http_status"], evidence["outcome"], evidence["exception"]),
            (200, "unclassified-reply", "AdapterError"))
        self.assertEqual(self.model.actions, ["start"])
        self.assertEqual(self.library.sessions, [])
        self.assertEqual(self.model.commands, [])

    def test_own_unclassified_start_observes_inactive_and_restores_without_retry(self):
        self.own_unclassified(True)

    def test_own_unclassified_start_does_not_infer_our_ownership_without_active_read(self):
        self.own_unclassified(False)

    def test_non_json_start_wire_reply_keeps_status_and_discards_body(self):
        self.foreign()
        class NoSocket(socket.SocketType):
            def __init__(self, *args, **kwargs):
                raise AssertionError("sockets forbidden")
        with HueTLSFake() as fake, patch.object(socket, "socket", NoSocket):
            fake.payload, fake.content_type = b"private-value-only 192.0.2.77", "text/plain"
            transport = fake.attach(hue.HueHTTPS(fake.endpoint, bridge_id=fake.bridge_id,
                bridge_mac=fake.bridge_mac, context=fake.context, load_credentials=self.model._load))
            def start(*args, **kwargs):
                self.model.actions.append("start")
                return transport.stream_request(*args, **kwargs)
            with patch.object(self.model, "stream_request", start):
                output, code = self.run_check()
        self.assertEqual((code, output["steps"][-1]["message"]), (1, "foreign-preserved-start-unclassified"))
        evidence, = output["evidence"]["start_reply"]
        self.assertEqual((evidence["http_status"], evidence["body_key_tree"], evidence["exception"]),
            (200, dict(type="null"), "AdapterError"))
        self.assertNotIn("private-value-only", json.dumps(output))
        self.assertNotIn("192.0.2.77", json.dumps(output))
        self.assertEqual(self.model.actions, ["start"])
        self.assertEqual(self.library.sessions, [])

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
        self.assertLessEqual(output["timings"]["total_seconds"] - releases[0][0], 30)
        self.assertEqual(self.outcome(output, "stolen_to_inactive_seconds"), ["timeout"])
        self.assertNotIn("stolen_to_inactive_seconds", output["timings"])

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
        self.assertEqual([r["outcome"] for r in output["evidence"]["start_reply"]], ["accepted"] * 2)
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
        self.assertEqual(output["steps"][-1]["message"], "restore-failed")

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
                self.assertEqual(output["steps"][-1]["message"], "owner-not-preserved" if scenario in
                    ("inactive", "other") else "start-unconfirmed" if scenario == "read-failure"
                    else "foreign-preserved-start-unclassified")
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

    def test_all_refuses_before_io_for_operator_transition(self):
        self.foreign()
        self.args.phase = "all"
        output, code = self.run_check()
        self.assertEqual(code, 2)
        self.assertEqual(output["steps"][-1]["message"], "phase-all-needs-operator-transition")
        self.assertEqual(self.model.actions, [])
        self.assertEqual(self.model.http, [])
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

    def test_native_gradient_effect_and_dynamic_snapshots_refuse_before_writes(self):
        member = self.model.resources["light"][0]
        original = deepcopy(member)
        unsafe = [dict(gradient=dict(points=[dict(color=dict(xy=dict(x=.4, y=.3)))])),
            dict(effects=dict(status="candle")), dict(effects=dict(effect="prism")),
            dict(effects_v2=dict(status=dict(effect="sparkle"))),
            dict(effects_v2=dict(action=dict(effect="fire"))),
            dict(timed_effects=dict(status="sunrise")), dict(timed_effects=dict(effect="sunset")),
            dict(signaling=dict(signal="on_off")), dict(signaling=dict(status=dict(signal="alternating"))),
            dict(dynamics=dict(status="dynamic_palette")), dict(dynamics=dict(status="scene")),
            dict(dynamics=dict(status="none", speed_valid=True)), dict(active_scene="synthetic-private-scene")]
        for phase in ("own-release", "identify"):
            if phase == "identify":
                self.identify()
            for fields in unsafe:
                with self.subTest(phase=phase, fields=list(fields)):
                    member.clear()
                    member.update(deepcopy(original), **fields)
                    output, code = self.run_check()
                    self.assertEqual((code, output["steps"][-1]["message"]), (2, "snapshot-not-restorable"))
                    self.assertEqual(self.model.commands, [])
                    self.assertEqual(self.model.actions, [])
                    self.assertEqual(self.library.sessions, [])
                    self.assertNotIn("synthetic-private", json.dumps(output))

    def test_inactive_effect_capabilities_allow_static_snapshot(self):
        self.model.resources["light"][0].update(gradient=dict(points=[], points_capable=4),
            effects=dict(status="no_effect", effect_values=["candle"]),
            effects_v2=dict(status=dict(effect="no_effect")),
            timed_effects=dict(status="no_effect", effect_values=["sunrise"]),
            signaling=dict(status=dict(signal="no_signal"), signal_values=["on_off"]),
            dynamics=dict(status="none", speed=0, speed_valid=False))
        output, code = self.run_check()
        self.assertEqual((code, output["evidence"]["restore"]), (0, "confirmed"), output)

    def test_restored_end_state_skips_restore_entirely(self):
        self.model.end_state = "restored"
        with patch.object(check.Check, "restore", side_effect=AssertionError("unnecessary restore")) as restore:
            output, code = self.run_check()
        self.assertEqual((code, output["evidence"]["end_state"]), (0, "restored"))
        self.assertEqual(output["evidence"]["restore"], "confirmed")
        restore.assert_not_called()
        self.assertEqual(self.model.commands, [])

    def test_restore_skips_unchanged_members_and_gives_each_member_a_receipt(self):
        self.model.end_state = "restored"
        end = self.model.end
        def change_one(lost):
            self.model.resources["light"][0]["dimming"]["brightness"] = 5
            end(lost)
        with patch.object(self.model, "end", change_one):
            output, code = self.run_check()
        self.assertEqual((code, output["evidence"]["restore"]), (0, "confirmed"), output)
        self.assertEqual([c.element for c in self.model.commands], [0])
        self.model.end_state = "changed"
        self.model.ends.clear()
        self.model.commands.clear()
        dispatch, calls = check.restore_members, []
        def receipt(adapter, commands, *, context):
            calls.append((len(commands), adapter.clock().mono, context.deadline))
            return dispatch(adapter, commands, context=context)
        with patch.object(check, "restore_members", receipt):
            output, code = self.run_check()
        self.assertEqual(code, 0, output)
        self.assertEqual([c[0] for c in calls], [1, 1, 1])
        self.assertTrue(all(deadline - at == 3 for _, at, deadline in calls))
        self.assertGreater(calls[-1][1] - calls[0][1], 3)

    def test_stolen_read_only_poll_records_inactive_without_more_mutations(self):
        self.foreign("steal")
        release = hue_stream.HueEntertainment.release_if_owned
        def end(stream, area, **kwargs):
            result = release(stream, area, **kwargs)
            self.model.release_at = self.model.clock().mono + 2
            return result
        with patch.object(hue_stream.HueEntertainment, "release_if_owned", end):
            output, code = self.run_check()
        self.assertEqual((code, output["steps"][-1]["message"]), (1, "stolen"))
        self.assertGreaterEqual(output["timings"]["stolen_to_inactive_seconds"], 2)
        self.assertLessEqual(output["timings"]["stolen_to_inactive_seconds"], 30)
        self.assertEqual(self.model.actions, ["start"])
        self.assertEqual(self.model.commands, [])
        self.assertEqual(self.library.sessions, [])

    def test_pre_start_baseline_records_post_power_state_and_last_frame(self):
        self.model.resources["light"][0]["on"]["on"] = False
        self.model.end_state = "restored"  # retains the pre-Start power commands
        output, code = self.run_check()
        self.assertEqual(code, 0, output)
        baselines = [s for s in output["steps"] if s["step"] == "pre-start-baseline"]
        self.assertEqual([s["on_count"] for s in baselines], [3, 3])
        ends = [s for s in output["steps"] if s["step"] == "end-state"]
        self.assertTrue(all(s["behavior"] == "reverts-to-pre-stream" for s in ends))
        self.assertTrue(all(not any(s["baseline_changed"]) for s in ends))
        self.model.ends.clear()
        end = self.model.end
        def keep_frame(lost):
            for row in self.model.resources["light"]:
                row["on"]["on"] = True
                row["dimming"]["brightness"] = 5
                row["color"]["xy"] = hue._xy(dict(hue=0, sat=0))
                row["color_temperature"].update(mirek=None, mirek_valid=False)
            end(lost)
        with patch.object(self.model, "end", keep_frame):
            output, code = self.run_check()
        self.assertEqual(code, 0, output)
        ends = [s for s in output["steps"] if s["step"] == "end-state"]
        self.assertEqual(ends[0]["behavior"], "keeps-last-frame")

    def test_interrupt_before_stream_and_failed_interrupt_restore_keep_messages(self):
        stop = threading.Event()
        stop.signal = signal.SIGINT
        output, code = self.run_check(stop=stop)
        self.assertEqual((code, output["steps"][-1]["message"]), (128 + signal.SIGINT, "interrupted"))
        self.assertEqual(self.model.http, [])
        stop.signal = 0
        connect = self.library.connect
        def connect_then_interrupt(*args, **kwargs):
            session = connect(*args, **kwargs)
            write = session.write
            def interrupted(*a, **k):
                write(*a, **k)
                stop.signal = signal.SIGTERM
            session.write = interrupted
            return session
        self.model.fail_restore = True
        with patch.object(self.library, "connect", connect_then_interrupt):
            output, code = self.run_check(stop=stop)
        self.assertEqual(code, 128 + signal.SIGTERM)
        self.assertEqual(self.outcome(output, "restore"), ["failed"])
        self.assertEqual(output["steps"][-1]["message"], "interrupted")

    def test_not_sent_start_is_refused(self):
        self.foreign()
        with patch.object(hue_stream.HueEntertainment, "_start", side_effect=hue_stream.StreamRefusal("deadline-exceeded")):
            output, code = self.run_check()
        self.assertEqual((code, output["verdict"]), (2, "refused"))
        self.assertEqual(self.outcome(output, "foreign-start"), ["not-sent"])
        self.assertEqual(self.model.actions, [])

    def test_close_failure_clears_authority_and_keeps_real_failure_word(self):
        self.foreign("steal")
        material, close = [], hue.HueBridge.close
        def transport(*a, **kwargs):
            material.append(kwargs["load_credentials"]())
            return self.model
        def fail(bridge):
            close(bridge)
            raise RuntimeError("synthetic-private-close")
        with patch.object(hue.HueBridge, "close", fail):
            output, code = check.execute(self.args, environ={}, clock=self.model.clock, wait=self.model.clock.advance,
                transport_factory=transport, library_loader=lambda: self.library)
        self.assertEqual((code, output["steps"][-1]["message"]), (1, "stolen"))
        self.assertEqual(material, [{}])
        self.assertTrue(any(s.get("message") == "cleanup-failed" for s in output["steps"]))
        self.assertNotIn("synthetic-private-close", json.dumps(output))

    def test_close_failure_after_success_marks_failed_and_clears_authority(self):
        self.foreign()
        captured, close = [], hue.HueBridge.close
        def transport(*a, **kwargs):
            captured.append(kwargs["load_credentials"]())
            return self.model
        def fail(bridge):
            close(bridge)
            raise RuntimeError("synthetic-private-close")
        with patch.object(hue.HueBridge, "close", fail):
            output, code = check.execute(self.args, environ={}, clock=self.model.clock, wait=self.model.clock.advance,
                transport_factory=transport, library_loader=lambda: self.library)
        self.assertEqual((code, output["verdict"]), (1, "failed"))
        self.assertEqual(captured, [{}])
        self.assertEqual(output["steps"][-1]["message"], "cleanup-failed")

    def test_identify_element_and_channel_order_exclusivity_privacy_and_close(self):
        binding = deepcopy(self.row["options"]["binding"])
        binding["elements"] = [binding["elements"][i] for i in (2, 0, 1)]
        for element in binding["elements"]:
            element["name"] = "synthetic-private-element"
        # Local channel indexes need not be wire IDs or enumeration order.
        binding["channels"] = [[wire, local + 10] for wire, local in binding["channels"]]
        binding["strip_order"] = [local + 10 for local in binding["strip_order"]]
        self.identify(seconds=1.5, binding=binding)
        observations, step = [], check.Check.step
        def observe(probe, name, *a, **kw):
            if name == "element":
                rows = self.model.resources["light"]
                observations.append([i for i, row in enumerate(rows) if row["on"]["on"]])
            return step(probe, name, *a, **kw)
        with patch.object(check.Check, "step", observe):
            output, code = self.run_check()
        self.assertEqual((code, output["evidence"]["restore"]), (0, "confirmed"), output)
        self.assertEqual(observations, [[2], [0], [1]])
        initial = self.model.commands[:9]
        self.assertEqual([c.element for c in initial if c.fields["on"]["on"]], [2, 0, 1])
        for start in range(0, 9, 3):
            self.assertEqual([c.fields["on"]["on"] for c in initial[start:start+3]], [False, False, True])
            self.assertEqual(initial[start+2].fields["dimming"]["brightness"], 10)
        self.assertEqual(self.model.actions, ["start"])
        self.assertEqual(len(self.library.sessions), 1)
        session = self.library.sessions[0]
        self.assertTrue(session.closed and session.notified)
        native_order = []
        for at, frame in session.frames:
            channels = list(struct.iter_unpack("!BHHH", frame[52:]))
            lit = [(wire, (r, g, b)) for wire, r, g, b in channels if r or g or b]
            self.assertEqual(len(lit), 1)
            self.assertEqual(lit[0][1], hue_dtls.rgb16(dict(hue=0, sat=0), 10))
            self.assertEqual(len(channels), len(binding["channels"]))
            if not native_order or native_order[-1] != lit[0][0]:
                native_order.append(lit[0][0])
        expected = dict((local, wire) for wire, local in binding["channels"])
        self.assertEqual(native_order, [expected[k] for k in binding["strip_order"]])
        self.assertTrue(all(b[0] - a[0] >= .05 - 1e-8 for a, b in zip(session.frames, session.frames[1:])))
        self.assertLessEqual(session.frames[-1][0], self.model.ends[0][1])
        for name, count in (("element", 3), ("channel", 4)):
            items = [s for s in output["steps"] if s["step"] == name]
            self.assertEqual([s["ordinal"] for s in items], list(range(1, count+1)))
            self.assertTrue(all(s["seconds"] == 1.5 for s in items))
            self.assertTrue(all(s.keys() == {"step", "outcome", "ordinal", "seconds"} for s in items))
        public = json.dumps(output)
        for private in (str(self.files.root), "synthetic-private", self.model.binding.area,
                        *(e.light for e in self.model.binding.elements)):
            self.assertNotIn(private, public)

    def test_identify_interrupts_in_both_passes_restore_and_send_no_more_frames(self):
        self.identify()
        for phase in ("element", "channel"):
            with self.subTest(phase=phase):
                stop = threading.Event()
                self.model.ends.clear()
                self.model.commands.clear()
                self.library.sessions.clear()
                step = check.Check.step
                def interrupt(probe, name, *a, **kw):
                    result = step(probe, name, *a, **kw)
                    if name == phase and kw.get("ordinal") == 1:
                        stop.signal = signal.SIGTERM
                    return result
                with patch.object(check.Check, "step", interrupt):
                    output, code = self.run_check(stop=stop)
                self.assertEqual(code, 128 + signal.SIGTERM)
                self.assertEqual(output["evidence"]["restore"], "confirmed", output)
                self.assertEqual(len(self.outcome(output, phase)), 1)
                self.assertEqual(output["steps"][-1]["message"], "interrupted")
                for session in self.library.sessions:
                    self.assertTrue(session.closed)
                    self.assertLessEqual(session.frames[-1][0], self.model.ends[-1][1])

    def test_identify_pass_b_reads_authoritative_area_for_every_frame(self):
        self.identify(seconds=2)
        reads, frame = [], check.identify_frame
        def area_reads():
            return sum(method == "GET" and path == ROOT for method, path, *_ in self.model.http)
        def frame_count():
            return sum(len(session.frames) for session in self.library.sessions)
        def observe(*args, **kwargs):
            before, frames = area_reads(), frame_count()
            result = frame(*args, **kwargs)
            reads.append((kwargs["start"], area_reads() - before, frame_count() - frames))
            return result
        with patch.object(check, "identify_frame", observe):
            output, code = self.run_check()
        self.assertEqual(code, 0, output)
        streams = [s for s in output["steps"] if s["step"] == "stream"]
        self.assertTrue(all(s["frames"] > 1 for s in streams))
        self.assertEqual(len(reads), sum(s["frames"] for s in streams))
        self.assertEqual(sum(start for start, _, _ in reads), 1)
        self.assertTrue(all(written == 1 for _, _, written in reads))
        self.assertGreaterEqual(reads[0][1], 4)  # two guards plus idle/claimed readbacks
        # Count actual authoritative GETs within each frame operation, including
        # continuing items' first frames. Removing either fresh read must fail.
        self.assertEqual([count for _, count, _ in reads[1:]], [2] * (len(reads) - 1))

    def assert_identify_guard_refusal(self, target, projection):
        self.identify(seconds=2)
        frame, authoritative = check.identify_frame, hue.HueBridge.authoritative
        guard, write = hue.HueBridge._guard, hue.HueAdapter._stream_write
        state = dict(active=False, calls=0, reads=0, reject=False)
        attempted, rejected = [], []
        def frames():
            return sum(len(session.frames) for session in self.library.sessions)
        def observe(adapter, *args, **kwargs):
            state["calls"] += 1
            channel = adapter.bridge._stream._library.channel
            state.setdefault("first_channel", channel)
            state["active"] = (state["calls"] == target if isinstance(target, int)
                else channel != state["first_channel"])
            state["reads"], state["reject"] = 0, False
            try:
                return frame(adapter, *args, **kwargs)
            finally:
                state["active"] = state["reject"] = False
        def read(bridge, adapter, *args, **kwargs):
            result = authoritative(bridge, adapter, *args, **kwargs)
            if state["active"]:
                state["reads"] += 1
                if state["reads"] == 2:
                    # The authoritative reads passed. Invalidate the pure
                    # guard at the final tool boundary, before the send lane.
                    state["reject"] = True
                    rejected.append(frames())
                    if not self.library.sessions:
                        # No DTLS session exists to close yet; model the
                        # unused claim expiring while cleanup polls inactive.
                        self.model.release_at = self.model.clock().mono + .75
            return result
        def project(bridge, adapter, at):
            return projection if state["reject"] else guard(bridge, adapter, at)
        def send(adapter, kind, *args, **kwargs):
            if state["reject"] and kind == "stream":
                attempted.append(kind)
            return write(adapter, kind, *args, **kwargs)
        with patch.object(check, "identify_frame", observe), \
                patch.object(hue.HueBridge, "authoritative", read), \
                patch.object(hue.HueBridge, "_guard", project), \
                patch.object(hue.HueAdapter, "_stream_write", send):
            output, code = self.run_check()
        self.assertEqual((code, output["verdict"], output["evidence"]["restore"]),
                         (1, "failed", "confirmed"), output)
        self.assertEqual(len(rejected), 1)
        self.assertEqual(frames(), rejected[0])
        # The lower lane also guards. This assertion specifically protects the
        # tool's per-frame check: removing it must attempt the lane and fail.
        self.assertEqual(attempted, [])
        self.assertTrue(all(session.closed for session in self.library.sessions))

    def test_identify_guard_blocks_first_frame_after_claim(self):
        self.assert_identify_guard_refusal(1, (False, False))

    def test_identify_guard_blocks_continuing_frame(self):
        self.assert_identify_guard_refusal(2, (True, True))

    def test_identify_guard_blocks_first_frame_of_next_channel(self):
        self.assert_identify_guard_refusal("next-channel", (False, False))

    def test_identify_accepts_unreviewed_readout_roles_and_channel_order(self):
        resources = {kind: {r["id"]: r for r in rows} for kind, rows in self.model.resources.items()}
        candidate = hue_binding_readout.candidate(resources, self.model.binding.area, self.model.area())
        self.assertTrue(all(e["path_role"] == "outer" for e in candidate["elements"]))
        # Candidate order/roles are precisely what this attended phase reviews.
        candidate["strip_order"].reverse()
        self.identify(binding=candidate)
        output, code = self.run_check()
        self.assertEqual((code, output["evidence"]["restore"]), (0, "confirmed"), output)
        wire_for = {local: wire for wire, local in candidate["channels"]}
        lit_order = []
        for at, frame in self.library.sessions[0].frames:
            lit_order.extend(wire for wire, r, g, b in struct.iter_unpack("!BHHH", frame[52:]) if r or g or b)
        self.assertEqual(lit_order, [wire_for[channel] for channel in candidate["strip_order"]])

    def test_bridge_only_raw_identify_leaves_row_state_byte_identical(self):
        resources = {kind: {r["id"]: r for r in rows} for kind, rows in self.model.resources.items()}
        candidate = hue_binding_readout.candidate(resources, self.model.binding.area, self.model.area())
        self.assertTrue(all((e["kind"], e["path_role"]) == ("other", "outer") for e in candidate["elements"]))
        self.identify(binding=candidate)
        self.row["options"].pop("binding")
        self.files.write()
        row_state = self.files.state / "lights" / "area"
        row_state.mkdir(parents=True, mode=0o700)
        (row_state / "binding.json").write_bytes(b'{"synthetic":"bridge-only-fingerprint"}\n')
        (self.recovery / "retained.json").write_bytes(b'{"synthetic":"prior-recovery"}\n')
        def contents(root):
            return {str(p.relative_to(root)): (p.stat().st_mode, p.read_bytes() if p.is_file() else None)
                for p in root.rglob("*")}
        before = contents(row_state), contents(self.recovery)
        modes, step = [], check.Check.step
        def observe(probe, name, *args, **kwargs):
            if name == "snapshot":
                modes.append((self.files.state / "tools" / "hue-identify").stat().st_mode & 0o777)
            return step(probe, name, *args, **kwargs)
        with patch.object(check.Check, "step", observe), \
                patch.object(hue, "build_layout", side_effect=AssertionError("TV layout forbidden")), \
                patch.object(hue.HueAdapter, "apply_colours", side_effect=AssertionError("scene path forbidden")):
            output, code = self.run_check()
        self.assertEqual((code, output["evidence"]["restore"]), (0, "confirmed"), output)
        self.assertEqual(modes, [0o700])
        self.assertEqual(before, (contents(row_state), contents(self.recovery)))
        self.assertFalse((self.files.state / "tools" / "hue-identify").exists())
        self.assertEqual(self.model.actions, ["start"])
        self.assertEqual(self.outcome(output, "element"), ["shown"] * 3)
        self.assertEqual(self.outcome(output, "channel"), ["shown"] * len(candidate["strip_order"]))
        self.assertTrue(self.library.sessions[0].closed)

    def test_bridge_only_other_phases_still_refuse_and_candidate_must_be_unique(self):
        path = self.identify()
        binding = self.row["options"].pop("binding")
        self.files.write()
        for phase in ("own-release", "foreign-active"):
            self.args.phase, self.args.operator_confirmed_sync_on = phase, True
            output, code = self.run_check()
            self.assertEqual((code, output["steps"][-1]["message"]), (2, "not-bound"))
        self.args.phase = "identify"
        path.write_text(json.dumps(dict(bindings=[binding, dict(binding, area=ref("entertainment_configuration", 99)["rid"])])))
        output, code = self.run_check()
        self.assertEqual((code, output["steps"][-1]["message"]), (2, "candidate-area-mismatch"))
        self.assertEqual(self.model.http, [])

    def test_bridge_only_candidate_overlap_refuses_before_writes(self):
        self.identify()
        binding = self.row["options"].pop("binding")
        other = light("another-area", "hue", index=3)
        other["devices"] = deepcopy(self.row["devices"])
        other["endpoint"] = deepcopy(self.row["endpoint"])
        other["options"] = dict(self.row["options"], binding=binding)
        self.files.value["lights"].append(other)
        self.files.write()
        output, code = self.run_check()
        self.assertEqual((code, output["steps"][-1]["message"]), (2, "binding-overlap"), output)
        self.assertEqual(self.model.http, [])
        self.assertEqual(self.model.commands, [])
        self.assertEqual(self.model.actions, [])

    def test_bridge_only_candidate_live_light_and_device_mismatch_refuse(self):
        path = self.identify()
        binding = self.row["options"].pop("binding")
        self.files.write()
        for field in ("light", "device"):
            with self.subTest(field=field):
                wrong = deepcopy(binding)
                wrong["elements"][0][field] = ref(field, 99)["rid"]
                path.write_text(json.dumps(dict(bindings=[wrong])))
                output, code = self.run_check()
                self.assertEqual((code, output["steps"][-1]["message"]), (2, "binding-mismatch"), output)
        self.assertEqual(self.model.commands, [])
        self.assertEqual(self.model.actions, [])
        self.assertEqual(self.library.sessions, [])

    def test_bridge_only_identify_requires_stored_authority(self):
        self.identify()
        self.row["options"].pop("binding")
        self.files.write()
        with patch.object(v3.CredentialCustody, "load", return_value=None):
            output, code = self.run_check()
        self.assertEqual((code, output["steps"][-1]["message"]), (2, "not-paired"))
        self.assertEqual(self.model.http, [])
        self.assertEqual(self.model.commands, [])

    def test_live_renderer_and_device_chain_mismatch_refuses_before_writes(self):
        self.identify()
        resources = deepcopy(self.model.resources)
        for kind, field, target in (("entertainment", "renderer_reference", "light"),
                ("entertainment", "owner", "device"), ("light", "owner", "device")):
            with self.subTest(kind=kind, field=field):
                self.model.resources = deepcopy(resources)
                self.model.resources[kind][0][field] = ref(target, 99)
                output, code = self.run_check()
                self.assertEqual((code, output["steps"][-1]["message"]), (2, "binding-mismatch"), output)
        self.assertEqual(self.model.commands, [])
        self.assertEqual(self.model.actions, [])
        self.assertEqual(self.library.sessions, [])

    def test_identify_element_hold_polls_at_half_second_intervals(self):
        self.identify(seconds=1.5)
        reads, idle = [], check.Check.require_idle
        def observe(probe):
            if len(self.model.commands) == 3:
                reads.append(self.model.clock().mono)
            return idle(probe)
        with patch.object(check.Check, "require_idle", observe):
            output, code = self.run_check()
        self.assertEqual(code, 0, output)
        # Ignore the next item's pre-command guards; transport pacing can add
        # time to each hold read, but cannot shorten the half-second interval.
        self.assertGreaterEqual(len(reads), 3)
        self.assertTrue(all(.5 <= b - a <= .75 for a, b in zip(reads[:2], reads[1:3])))

    def test_identify_retains_own_failure_journal_without_row_recovery_writes(self):
        self.identify()
        self.row["options"].pop("binding")
        self.files.write()
        request = self.model.request
        def takeover(method, path, *args, **kwargs):
            result = request(method, path, *args, **kwargs)
            if method == "PUT" and "/light/" in path:
                self.model.external()
            return result
        with patch.object(self.model, "request", takeover):
            output, code = self.run_check()
        self.assertEqual((code, output["evidence"]["restore"]), (1, "failed"))
        journal = self.files.state / "tools" / "hue-identify"
        self.assertEqual(journal.stat().st_mode & 0o777, 0o700)
        self.assertTrue(list(journal.glob("*.json")))
        self.assertEqual(list(self.recovery.iterdir()), [])
        self.assertFalse((self.files.state / "lights").exists())

    def test_identify_pass_cleans_only_own_record_and_locks(self):
        self.identify()
        tool = self.files.state / "tools" / "hue-identify"
        tool.parent.mkdir(mode=0o700)
        tool.mkdir(mode=0o700)
        other_key, other_output = "ab" * 32, "cd" * 32
        evidence = {
            other_key + ".json": json.dumps(dict(version=1, binding="other-area", epoch=0,
                outputs=[other_output], serial=1, pending={"1": dict(kind="stream", fields={}, element=None)},
                quarantined=True, monitors=[])).encode(),
            other_key + ".lock": b"",
            "output-" + other_output + ".lock": b"",
            "retained-evidence": b"synthetic-private-inspection\n",
        }
        for name, raw in evidence.items():
            path = tool / name
            path.write_bytes(raw)
            path.chmod(0o600)
        before = {p.name: (p.stat().st_mode, p.read_bytes()) for p in tool.iterdir()}
        output, code = self.run_check()
        self.assertEqual((code, output["evidence"]["restore"]), (0, "confirmed"), output)
        self.assertEqual({p.name: (p.stat().st_mode, p.read_bytes()) for p in tool.iterdir()}, before)

    def test_identify_changed_candidate_refuses_until_original_retry_clears_evidence(self):
        path = self.identify()
        original = deepcopy(self.row["options"].pop("binding"))
        self.files.write()
        request = self.model.request
        def takeover(method, path, *args, **kwargs):
            result = request(method, path, *args, **kwargs)
            if method == "PUT" and "/light/" in path:
                self.model.external()
            return result
        with patch.object(self.model, "request", takeover):
            output, code = self.run_check()
        self.assertEqual((code, output["evidence"]["restore"]), (1, "failed"))
        tool = self.files.state / "tools" / "hue-identify"
        records = {p.name: p.read_bytes() for p in tool.glob("*.json")}
        self.assertTrue(records)
        self.model.idle()
        changed = deepcopy(original)
        changed["strip_order"] = list(reversed(changed["strip_order"]))
        path.write_text(json.dumps(dict(bindings=[changed])))
        before = len(self.model.commands), len(self.model.actions)
        output, code = self.run_check()
        self.assertEqual((code, output["verdict"], output["steps"][-1]["message"]),
                         (2, "refused", "identify-evidence-pending"), output)
        self.assertEqual((len(self.model.commands), len(self.model.actions)), before)
        self.assertEqual({p.name: p.read_bytes() for p in tool.glob("*.json")}, records)
        path.write_text(json.dumps(dict(bindings=[original])))
        output, code = self.run_check()
        self.assertEqual((code, output["evidence"]["restore"]), (0, "confirmed"), output)
        self.assertFalse(tool.exists())
        path.write_text(json.dumps(dict(bindings=[changed])))
        output, code = self.run_check()
        self.assertEqual((code, output["evidence"]["restore"]), (0, "confirmed"), output)
        self.assertFalse(tool.exists())

    def test_identify_bound_row_refuses_own_pending_or_quarantined_recovery(self):
        self.identify()
        binding = self.model.binding
        key = hue.revision(sorted(e.light for e in binding.elements))
        journal = self.recovery / (key + ".json")
        record = dict(version=1, binding=hue.revision(binding.physical()), epoch=0,
            outputs=sorted(hue.revision(e.light) for e in binding.elements), serial=1,
            pending={}, quarantined=False, monitors=[])
        for pending, quarantined in (({"1": dict(kind="stream", fields={}, element=None)}, False), ({}, True)):
            with self.subTest(pending=bool(pending), quarantined=quarantined):
                journal.write_text(json.dumps(dict(record, pending=pending, quarantined=quarantined)))
                journal.chmod(0o600)
                before = {p.name: (p.stat().st_mode, p.read_bytes()) for p in self.recovery.iterdir()}
                output, code = self.run_check()
                self.assertEqual((code, output["verdict"], output["steps"][-1]["message"]),
                                 (2, "refused", "row-recovery-pending"), output)
                self.assertEqual({p.name: (p.stat().st_mode, p.read_bytes()) for p in self.recovery.iterdir()}, before)
                self.assertEqual(self.model.http, [])
                self.assertFalse((self.files.state / "tools").exists())
        # A clean final journal remains byte-identical and does not block identify.
        journal.write_text(json.dumps(record))
        before = journal.read_bytes()
        output, code = self.run_check()
        self.assertEqual(code, 0, output)
        self.assertEqual(journal.read_bytes(), before)
        self.assertEqual(list(self.recovery.iterdir()), [journal])

    def test_identify_bound_row_checks_older_grouping_recovery_read_only(self):
        self.identify()
        binding = self.model.binding
        outputs = sorted(hue.revision(e.light) for e in binding.elements)
        old_key = hue.revision([binding.elements[0].light])
        journal = self.recovery / (old_key + ".json")
        record = dict(version=1, binding="old-grouping", outputs=[hue.revision(binding.elements[0].light)],
            epoch=0, serial=1, pending={}, quarantined=False, monitors=[])
        # The current grouping's clean record must not hide an older one.
        current = self.recovery / (hue.revision(sorted(e.light for e in binding.elements)) + ".json")
        work_items = (dict(pending={"1": dict(kind="stream", fields={}, element=None)}),
            dict(quarantined=True), dict(monitors=[{}]), dict(backoff=dict(k=1)))
        for current_exists, work in ((exists, work) for exists in (False, True) for work in work_items):
            with self.subTest(current_exists=current_exists, work=work):
                if current_exists:
                    current.write_text(json.dumps(dict(record, binding=hue.revision(binding.physical()), outputs=outputs)))
                    current.chmod(0o600)
                journal.write_text(json.dumps(dict(record, **work)))
                journal.chmod(0o600)
                before = {p.name: (p.stat().st_mode, p.read_bytes()) for p in self.recovery.iterdir()}
                with patch.object(hue.HueRecoveryJournal, "_claim") as claim, \
                        patch.object(hue.HueRecoveryJournal, "save") as save:
                    output, code = self.run_check()
                self.assertEqual((code, output["verdict"], output["steps"][-1]["message"]),
                                 (2, "refused", "row-recovery-pending"), output)
                claim.assert_not_called()
                save.assert_not_called()
                self.assertEqual({p.name: (p.stat().st_mode, p.read_bytes()) for p in self.recovery.iterdir()}, before)
                self.assertEqual(self.model.http, [])
                self.assertFalse((self.files.state / "tools").exists())

    def test_identify_bound_row_allows_clean_overlap_and_disjoint_pending_record(self):
        self.identify()
        output_key = hue.revision(self.model.binding.elements[0].light)
        for key, outputs, pending in (("ab" * 32, [output_key], {}),
                ("cd" * 32, ["ef" * 32], {"1": dict(kind="stream", fields={}, element=None)})):
            path = self.recovery / (key + ".json")
            path.write_text(json.dumps(dict(version=1, outputs=outputs, pending=pending,
                quarantined=False, monitors=[])))
            path.chmod(0o600)
        before = {p.name: (p.stat().st_mode, p.read_bytes()) for p in self.recovery.iterdir()}
        output, code = self.run_check()
        self.assertEqual(code, 0, output)
        self.assertEqual({p.name: (p.stat().st_mode, p.read_bytes()) for p in self.recovery.iterdir()}, before)

    def test_identify_bound_row_refuses_unreadable_or_torn_older_grouping(self):
        self.identify()
        for suffix, raw, mode in ((".json", b"not-json", 0o600),
                (".json", b"[]", 0o600), (".json", b'{}', 0o600),
                (".json", b'{"outputs":[{}]}', 0o600),
                (".json", b'{"outputs":[]}', 0o644), (".pending", b"{}", 0o600)):
            with self.subTest(suffix=suffix, raw=raw, mode=mode):
                path = self.recovery / ("ab" * 32 + suffix)
                path.write_bytes(raw)
                path.chmod(mode)
                output, code = self.run_check()
                self.assertEqual((code, output["steps"][-1]["message"]), (2, "row-recovery-pending"), output)
                self.assertEqual(path.read_bytes(), raw)
                self.assertEqual(path.stat().st_mode & 0o777, mode)
                self.assertEqual(list(self.recovery.iterdir()), [path])
                path.unlink()
        self.assertEqual(self.model.http, [])
        self.assertEqual(self.model.commands, [])
        self.assertEqual(self.model.actions, [])

    def test_identify_bound_row_limits_recovery_scan(self):
        row = self.files.config().lights[1]
        raw = json.dumps(dict(outputs=["ab" * 32], pending={})).encode()
        for ordinal in range(1024):
            path = self.recovery / (f"{ordinal:064x}.json")
            path.write_bytes(raw)
            path.chmod(0o600)
        check.require_row_recovered(row)
        extra = self.recovery / (f"{1024:064x}.json")
        extra.write_bytes(raw)
        extra.chmod(0o600)
        with patch.object(hue.HueRecoveryJournal, "_read_record") as read, \
                patch.object(hue.HueRecoveryJournal, "_claim") as claim, \
                patch.object(hue.HueRecoveryJournal, "save") as save:
            with self.assertRaisesRegex(check.Refused, "^row-recovery-pending$"):
                check.require_row_recovered(row)
        read.assert_not_called()
        claim.assert_not_called()
        save.assert_not_called()
        self.assertEqual(len(list(self.recovery.iterdir())), 1025)

    def test_identify_bound_row_refuses_unreadable_or_torn_recovery(self):
        self.identify()
        key = hue.revision(sorted(e.light for e in self.model.binding.elements))
        for suffix, raw in ((".json", b"not-json"), (".pending", b"{}")):
            with self.subTest(suffix=suffix):
                path = self.recovery / (key + suffix)
                path.write_bytes(raw)
                path.chmod(0o600)
                output, code = self.run_check()
                self.assertEqual((code, output["steps"][-1]["message"]), (2, "row-recovery-pending"), output)
                self.assertEqual(path.read_bytes(), raw)
                path.unlink()
        self.assertEqual(self.model.http, [])
        self.assertEqual(self.model.commands, [])
        self.assertEqual(self.model.actions, [])

    def test_identify_refuses_recovery_namespace_collision(self):
        self.identify()
        self.row["options"]["recovery_directory"] = str(self.files.state / "tools" / "hue-identify")
        directory = Path(self.row["options"]["recovery_directory"])
        directory.parent.mkdir(mode=0o700)
        directory.mkdir(mode=0o700)
        self.files.write()
        output, code = self.run_check()
        self.assertEqual((code, output["steps"][-1]["message"]), (2, "identify-recovery-conflict"))
        self.assertEqual(list(directory.iterdir()), [])
        self.assertEqual(self.model.commands, [])

    def test_post_stream_nonstatic_state_can_be_repaired_before_static_confirmation(self):
        member = self.model.resources["light"][0]
        end, request = self.model.end, self.model.request
        fields = [dict(gradient=dict(points=[dict(color=dict(xy=dict(x=.4, y=.3)))])),
            dict(effects=dict(status="candle")), dict(dynamics=dict(status="dynamic_palette")),
            dict(timed_effects=dict(status="sunrise")), dict(signaling=dict(status=dict(signal="on_off")))]
        for phase in ("own-release", "identify"):
            if phase == "identify":
                self.identify()
            for native in fields:
                with self.subTest(phase=phase, native=list(native)):
                    self.model.ends.clear()
                    self.model.commands.clear()
                    def end_nonstatic(lost):
                        end(lost)
                        member.update(deepcopy(native))
                    def repair(method, path, body=None, **kwargs):
                        result = request(method, path, body, **kwargs)
                        if method == "PUT" and path.endswith("/" + member["id"]):
                            for key in native:
                                member.pop(key, None)  # model native static colour restoring this member
                        return result
                    with patch.object(self.model, "end", end_nonstatic), patch.object(self.model, "request", repair):
                        output, code = self.run_check()
                    self.assertEqual((code, output["evidence"]["restore"]), (0, "confirmed"), output)
                    self.assertEqual(member["dimming"]["brightness"], 60)
                    self.assertTrue(any(c.element == 0 and c.fields["dynamics"]["duration"] == 2000
                        for c in self.model.commands))

    def test_nonstatic_final_readback_fails_after_attempting_restore(self):
        self.identify()
        request = self.model.request
        inserted = []
        def keep_gradient(method, path, body=None, **kwargs):
            result = request(method, path, body, **kwargs)
            if self.model.ends and not inserted:
                inserted.append(True)
                self.model.resources["light"][0]["gradient"] = dict(points=[dict(color=dict(xy=dict(x=.4, y=.3)))])
            return result
        with patch.object(self.model, "request", keep_gradient):
            output, code = self.run_check()
        self.assertEqual((code, output["evidence"]["restore"]), (1, "failed"))
        self.assertEqual(output["steps"][-1]["message"], "restore-failed")
        self.assertEqual(self.model.resources["light"][0]["dimming"]["brightness"], 60)
        self.assertEqual(len([c for c in self.model.commands if c.fields["dynamics"]["duration"] == 2000]), 3)

    def test_matching_controls_with_nonstatic_state_still_need_restore(self):
        self.model.end_state = "restored"
        member = self.model.resources["light"][0]
        end, request = self.model.end, self.model.request
        def gradient(lost):
            end(lost)
            member["gradient"] = dict(points=[dict(color=dict(xy=dict(x=.4, y=.3)))])
        def repair(method, path, body=None, **kwargs):
            result = request(method, path, body, **kwargs)
            if method == "PUT" and path.endswith("/" + member["id"]):
                member.pop("gradient", None)
            return result
        with patch.object(self.model, "end", gradient), patch.object(self.model, "request", repair):
            output, code = self.run_check()
        self.assertEqual((code, output["evidence"]["restore"]), (0, "confirmed"), output)
        self.assertEqual([c.element for c in self.model.commands], [0])
        self.assertEqual(self.outcome(output, "restore"), ["confirmed"])

    def test_identify_active_mid_element_stops_immediately_and_restores_when_idle(self):
        self.identify()
        idle = check.Check.require_idle
        active_seen = []
        def takeover(probe):
            if len(self.model.commands) == 3 and not active_seen:
                self.model.external()
                active_seen.append(True)
            try:
                return idle(probe)
            except check.Refused as error:
                if error.args == ("area-active",):
                    self.model.idle()  # external owner releases; cleanup may restore
                raise
        with patch.object(check.Check, "require_idle", takeover):
            output, code = self.run_check()
        self.assertEqual((code, output["steps"][-1]["message"]), (1, "area-active"))
        self.assertEqual(output["evidence"]["restore"], "confirmed", output)
        self.assertEqual(self.outcome(output, "element"), [])
        self.assertEqual(self.library.sessions, [])
        self.assertEqual(self.model.actions, [])

    def test_identify_persistent_foreign_owner_blocks_restore(self):
        self.identify()
        request = self.model.request
        def takeover(method, path, *a, **kw):
            reply = request(method, path, *a, **kw)
            if method == "PUT" and "/light/" in path and len(self.model.commands) == 3:
                self.model.external()
            return reply
        with patch.object(self.model, "request", takeover):
            output, code = self.run_check()
        self.assertEqual(code, 1)
        self.assertEqual(output["evidence"]["restore"], "failed")
        self.assertEqual(len(self.model.commands), 3)
        self.assertEqual(self.library.sessions, [])

    def test_identify_requires_readback_of_exclusive_low_brightness_look(self):
        self.identify()
        request = self.model.request
        def false_ack(method, path, body=None, **kw):
            if method == "PUT" and "/light/" in path:
                return hue.ClipReply(200, dict(errors=[], data=[dict(rid=path.rsplit("/", 1)[1], rtype="light")]))
            return request(method, path, body, **kw)
        with patch.object(self.model, "request", false_ack):
            output, code = self.run_check()
        self.assertEqual(code, 1)
        self.assertEqual(output["evidence"]["restore"], "confirmed")
        self.assertEqual(self.outcome(output, "element"), [])
        self.assertEqual(self.library.sessions, [])
        self.assertEqual(self.outcome(output, "readback"), ["mismatch"])
        self.assertLess(next(i for i, s in enumerate(output["steps"]) if s["step"] == "readback"),
                        next(i for i, s in enumerate(output["steps"]) if s["step"] == "restore"))

    def test_identify_foreign_takeover_in_channel_pass_closes_without_further_frames(self):
        self.identify(seconds=2)
        connect = self.library.connect
        def take_over_after_frame(*args, **kw):
            session = connect(*args, **kw)
            write = session.write
            def takeover(*a, **k):
                write(*a, **k)
                self.model.external()
            session.write = takeover
            return session
        with patch.object(self.library, "connect", take_over_after_frame):
            output, code = self.run_check()
        self.assertEqual(code, 1)
        self.assertEqual(output["evidence"]["restore"], "failed")
        self.assertEqual(self.outcome(output, "channel"), [])
        self.assertEqual(len(self.library.sessions), 1)
        self.assertTrue(self.library.sessions[0].closed)
        self.assertEqual(len(self.library.sessions[0].frames), 1)
        self.assertEqual(self.model.actions, ["start"])

    def test_identify_candidate_custody_refuses_before_network_or_writes(self):
        candidate = self.identify()
        candidate.chmod(0o644)
        output, code = self.run_check()
        self.assertEqual((code, output["steps"][-1]["message"]), (2, "candidate-invalid"))
        candidate.chmod(0o600)
        link = self.files.root / "candidate-link"
        link.symlink_to(candidate)
        self.args.candidate = str(link)
        self.assertEqual(self.run_check()[1], 2)
        directory = self.files.root / "candidate-directory"
        directory.mkdir(mode=0o700)
        self.args.candidate = str(directory)
        self.assertEqual(self.run_check()[1], 2)
        fifo = self.files.root / "candidate-fifo"
        os.mkfifo(fifo, 0o600)
        self.args.candidate = str(fifo)
        self.assertEqual(self.run_check()[1], 2)
        private_dir = self.files.root / "candidate-parent"
        private_dir.mkdir(mode=0o755)
        unsafe_parent = private_dir / "candidate"
        unsafe_parent.write_text(candidate.read_text())
        unsafe_parent.chmod(0o600)
        self.args.candidate = str(unsafe_parent)
        self.assertEqual(self.run_check()[1], 2)
        self.args.candidate = str(candidate)
        hardlink = self.files.root / "candidate-hardlink"
        os.link(candidate, hardlink)
        self.assertEqual(self.run_check()[1], 2)
        self.assertEqual(self.model.http, [])
        self.assertEqual(self.model.commands, [])

    def test_identify_candidate_owner_and_opened_inode_custody(self):
        self.identify()
        original = os.fstat
        def wrong_owner(fd):
            info = original(fd)
            # Only change the candidate inode, not config/lock/authority.
            if info.st_ino == Path(self.args.candidate).stat().st_ino:
                info = SimpleNamespace(st_mode=info.st_mode, st_nlink=info.st_nlink,
                    st_size=info.st_size, st_uid=os.getuid()+1)
            return info
        with patch.object(os, "fstat", wrong_owner):
            output, code = self.run_check()
        self.assertEqual((code, output["steps"][-1]["message"]), (2, "candidate-invalid"))
        self.assertEqual(self.model.http, [])

    def test_identify_candidate_selection_is_unique_and_matches_pinned_outputs(self):
        path = self.identify()
        binding = json.loads(path.read_text())["bindings"][0]
        other = deepcopy(binding)
        other["area"] = ref("entertainment_configuration", 99)["rid"]
        path.write_text(json.dumps(dict(bindings=[other, binding])))
        output, code = self.run_check()
        self.assertEqual(code, 0, output)
        self.model.commands.clear()
        self.model.actions.clear()
        for candidates, word in (([binding, binding], "candidate-area-mismatch"),
                ([dict(binding, elements=[dict(e, light=ref("light", 99)["rid"]) if i == 0 else e
                    for i, e in enumerate(binding["elements"])])], "binding-mismatch")):
            path.write_text(json.dumps(dict(bindings=candidates)))
            output, code = self.run_check()
            self.assertEqual((code, output["steps"][-1]["message"]), (2, word))
        self.assertEqual(self.model.commands, [])
        self.assertEqual(self.model.actions, [])

    def test_identify_candidate_count_area_and_duration_refusals(self):
        candidate = self.identify()
        binding = deepcopy(self.row["options"]["binding"])
        binding["channels"] = binding["channels"][:-1]
        candidate.write_text(json.dumps(dict(bindings=[binding])))
        output, code = self.run_check()
        self.assertEqual((code, output["steps"][-1]["message"]), (2, "channel-count-mismatch"))
        binding["channels"] = [[i, i] for i in range(21)]
        candidate.write_text(json.dumps(dict(bindings=[binding])))
        output, code = self.run_check()
        self.assertEqual((code, output["steps"][-1]["message"]), (2, "too-many-channels"))
        binding["area"] = ref("entertainment_configuration", 99)["rid"]
        candidate.write_text(json.dumps(dict(bindings=[binding])))
        output, code = self.run_check()
        self.assertEqual((code, output["steps"][-1]["message"]), (2, "candidate-area-mismatch"))
        for seconds in (0, -1, 10.1, float("nan"), float("inf")):
            self.args.seconds = seconds
            self.assertEqual(self.run_check()[1], 2)
        self.assertEqual(self.model.commands, [])
        self.assertEqual(self.model.actions, [])
        self.assertEqual(self.library.sessions, [])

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


class Interactive(Fixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(patch.stopall)
        patch.object(socket, "socket", side_effect=AssertionError("sockets forbidden")).start()
        patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS forbidden")).start()

    def prepare(self, phase="identify-item", *, item=1, hold=1, quantising=False):
        if quantising:
            self.model = QuantisingBridge()
            self.library = Library(self.model)
        candidate = self.identify()
        self.args.phase, self.args.item, self.args.hold = phase, item if phase == "identify-item" else None, hold
        self.row["options"].pop("binding")
        self.files.write()
        return candidate

    def test_auto_identify_quantising_gamut_bridge_regression(self):
        self.prepare("identify", quantising=True)
        before = deepcopy(self.model.resources["light"])
        observations, step = [], check.Check.step
        def observe(probe, name, *args, **kwargs):
            if name == "element":
                observations.append(probe.read_members()[kwargs["ordinal"] - 1])
            return step(probe, name, *args, **kwargs)
        with patch.object(check.Check, "step", observe):
            output, code = self.run_check()
        self.assertEqual((code, output["evidence"]["restore"]), (0, "confirmed"), output)
        self.assertEqual(self.outcome(output, "element"), ["shown"] * 3)
        # Both former checks would reject this truthful native readback.
        neutral = hue._xy(dict(hue=0, sat=0))
        self.assertGreater(abs(observations[0]["brightness"] - 10), .1)
        self.assertTrue(any(abs(observations[0]["xy"][k] - neutral[k]) > .0001 for k in ("x", "y")))
        self.assertNotEqual(self.model.resources["light"], before)
        for actual, expected in zip(self.model.resources["light"], before):
            self.assertEqual(actual["on"], expected["on"])
            self.assertLessEqual(abs(actual["dimming"]["brightness"] - expected["dimming"]["brightness"]), 1)

    def item_expiry(self, item, hold):
        self.prepare(item=item, hold=hold, quantising=True)
        observed, step = [], check.Check.step
        def observe(probe, name, *args, **kwargs):
            if name == "element":
                observed.append([i + 1 for i, row in enumerate(self.model.resources["light"]) if row["on"]["on"]])
            return step(probe, name, *args, **kwargs)
        with patch.object(check.Check, "step", observe):
            output, code = self.run_check()
        self.assertEqual((code, output["verdict"], output["evidence"]["restore"]), (0, "passed", "confirmed"), output)
        self.assertEqual(observed, [[item]])
        self.assertEqual([(s["ordinal"], s["seconds"]) for s in output["steps"] if s["step"] == "element"], [(item, hold)])
        self.assertEqual(self.outcome(output, "channel"), [])
        self.assertEqual(self.model.actions, [])
        self.assertEqual(self.library.sessions, [])
        self.assertIsNone(output["light"])
        self.assertFalse((self.files.state / "tools" / "hue-identify").exists())
        for private in (str(self.files.root), self.model.binding.area, *(e.light for e in self.model.binding.elements)):
            self.assertNotIn(private, json.dumps(output))

    def test_item_first_hold_expiry_and_quantised_restore(self):
        self.item_expiry(1, 1)

    def test_item_last_default_hold_and_quantised_restore(self):
        self.item_expiry(len(self.model.binding.elements), 120)

    def test_item_and_hold_invalid_before_network(self):
        self.prepare()
        for item in (None, 0, -1, 4, 1.5, True):
            with self.subTest(item=item):
                self.args.item = item
                output, code = self.run_check()
                self.assertEqual((code, output["steps"][-1]["message"]), (2, "invalid-arguments"))
        self.args.item = 1
        for hold in (0, -1, .9, 600.1, float("nan"), float("inf"), True):
            with self.subTest(hold=hold):
                self.args.hold = hold
                self.assertEqual(self.run_check()[1], 2)
        self.assertEqual(self.model.http, [])
        self.assertEqual(self.model.commands, [])

    def signal_hold(self, phase, number, *, fail_restore=False):
        self.prepare(phase, hold=600, quantising=True)
        stop, signalled = threading.Event(), []
        advance = self.model.clock.advance
        def wait(seconds):
            advance(seconds)
            showing = bool(self.library.sessions) if phase == "identify-strip" else len(self.model.commands) == 3
            if showing and not signalled:
                signalled.append(self.model.clock().mono)
                self.model.fail_restore = fail_restore
                signal.raise_signal(number)
        with check.termination(stop):
            output, code = self.run_check(stop=stop, wait=wait)
        self.assertEqual(stop.signal, number)
        self.assertEqual(code, 1 if fail_restore else 0, output)
        self.assertEqual(output["verdict"], "failed" if fail_restore else "passed", output)
        self.assertEqual(output["evidence"]["restore"], "failed" if fail_restore else "confirmed", output)
        self.assertLess(output["timings"]["total_seconds"], 30)
        self.assertFalse(any(s.get("message") == "interrupted" for s in output["steps"]))
        for session in self.library.sessions:
            self.assertTrue(session.closed and session.notified)
            self.assertTrue(all(at <= signalled[0] for at, _ in session.frames))
        if not fail_restore:
            self.assertFalse((self.files.state / "tools" / "hue-identify").exists())

    def test_item_sigint_is_normal_and_restores(self):
        self.signal_hold("identify-item", signal.SIGINT)

    def test_item_sigterm_is_normal_and_restores(self):
        self.signal_hold("identify-item", signal.SIGTERM)

    def test_normal_signal_cannot_hide_restore_failure(self):
        self.signal_hold("identify-item", signal.SIGINT, fail_restore=True)

    def test_strip_sigint_is_normal_and_closes(self):
        self.signal_hold("identify-strip", signal.SIGINT)

    def test_strip_sigterm_is_normal_and_closes(self):
        self.signal_hold("identify-strip", signal.SIGTERM)

    def test_strip_signal_during_frame_receipt_is_a_normal_hold_end(self):
        self.prepare("identify-strip", hold=120)
        for target in (1, 3):
            with self.subTest(frame=target):
                self.model.ends.clear()
                self.library.sessions.clear()
                stop = threading.Event()
                connect = self.library.connect
                def signal_from_write(*args, **kwargs):
                    session = connect(*args, **kwargs)
                    write = session.write
                    def send(*a, **k):
                        write(*a, **k)
                        if len(session.frames) == target:
                            signal.raise_signal(signal.SIGINT)
                    session.write = send
                    return session
                with check.termination(stop), patch.object(self.library, "connect", signal_from_write):
                    output, code = self.run_check(stop=stop)
                self.assertEqual((code, output["evidence"]["restore"]), (0, "confirmed"), output)
                session, = self.library.sessions
                self.assertEqual(len(session.frames), target)
                self.assertTrue(session.closed and session.notified)
                self.assertEqual(self.outcome(output, "first-channel"), ["shown"])

    def test_strip_expiry_first_candidate_channel_only(self):
        path = self.prepare("identify-strip", hold=2)
        candidate = json.loads(path.read_text())["bindings"][0]
        candidate["strip_order"].reverse()
        path.write_text(json.dumps(dict(bindings=[candidate])))
        output, code = self.run_check()
        self.assertEqual((code, output["evidence"]["restore"]), (0, "confirmed"), output)
        self.assertEqual(self.outcome(output, "first-channel"), ["shown"])
        self.assertEqual(self.outcome(output, "element") + self.outcome(output, "channel"), [])
        self.assertFalse(any("ordinal" in s for s in output["steps"]))
        self.assertEqual(self.model.actions, ["start"])
        session, = self.library.sessions
        self.assertTrue(session.closed and session.notified)
        wire = {local: wire for wire, local in candidate["channels"]}[candidate["strip_order"][0]]
        for at, frame in session.frames:
            self.assertEqual([(w, (r, g, b)) for w, r, g, b in struct.iter_unpack("!BHHH", frame[52:]) if r or g or b],
                             [(wire, hue_dtls.rgb16(dict(hue=0, sat=0), 10))])
        shown, = [s for s in output["steps"] if s["step"] == "first-channel"]
        self.assertEqual(shown["seconds"], 2)

    def test_interactive_preconditions_and_live_candidate_verification(self):
        path = self.prepare()
        for phase in ("identify-item", "identify-strip"):
            self.args.phase, self.args.item = phase, 1 if phase == "identify-item" else None
            path.chmod(0o644)
            self.assertEqual(self.run_check()[1], 2)
            self.assertEqual(self.model.http, [])
            path.chmod(0o600)
            self.model.external()
            output, code = self.run_check()
            self.assertEqual((code, output["steps"][-1]["message"]), (2, "area-active"))
            self.model.idle()
            self.model.resources["entertainment"][0]["owner"] = ref("device", 99)
            output, code = self.run_check()
            self.assertEqual((code, output["steps"][-1]["message"]), (2, "binding-mismatch"))
            self.assertIn("rejected", self.outcome(output, "candidate"))
            self.model.resources["entertainment"] = deepcopy(Bridge().resources["entertainment"])
            self.model.http.clear()
        self.assertEqual(self.model.commands + self.model.actions + self.library.sessions, [])

    def test_item_command_rejection_is_recorded_before_failure(self):
        self.prepare()
        self.model.fail_restore = True
        output, code = self.run_check()
        self.assertEqual(code, 1, output)
        self.assertEqual(self.outcome(output, "command"), ["rejected"])
        self.assertEqual(self.outcome(output, "element"), [])

    def test_own_release_tolerates_quantised_end_state_and_skips_restore(self):
        self.model.end_state = "restored"
        end = self.model.end
        def quantise(lost):
            for row in self.model.resources["light"]:
                row["dimming"]["brightness"] = round(row["dimming"]["brightness"] * 254 / 100) * 100 / 254
            end(lost)
        with patch.object(self.model, "end", quantise):
            output, code = self.run_check()
        self.assertEqual((code, output["evidence"]["end_state"]), (0, "restored"), output)
        self.assertEqual(self.model.commands, [])
        self.assertEqual(self.outcome(output, "restore"), ["skipped"])
        self.assertTrue(all(s["behavior"] == "reverts-to-pre-stream" and not any(s["baseline_changed"])
                            for s in output["steps"] if s["step"] == "end-state"))

    def test_restore_writes_only_members_outside_tolerance(self):
        self.model.end_state = "restored"
        end = self.model.end
        def quantise_and_change_one(lost):
            for index, row in enumerate(self.model.resources["light"]):
                row["dimming"]["brightness"] = 5 if index == 0 else row["dimming"]["brightness"] + .25
                row["color_temperature"]["mirek"] += 1
            end(lost)
        with patch.object(self.model, "end", quantise_and_change_one):
            output, code = self.run_check()
        self.assertEqual((code, output["evidence"]["restore"]), (0, "confirmed"), output)
        self.assertEqual([c.element for c in self.model.commands], [0])

    def test_own_release_recognises_quantised_neutral_last_frame(self):
        end = self.model.end
        def keep_quantised_frame(lost):
            for row in self.model.resources["light"]:
                row["color"]["xy"] = dict(x=.31, y=.33)
                row["color_temperature"].update(mirek=None, mirek_valid=False)
            end(lost)
        request = self.model.request
        def quantised_readback(*args, **kwargs):
            reply = request(*args, **kwargs)
            for row in self.model.resources["light"]:
                if row["dimming"]["brightness"] == 5:
                    row["dimming"]["brightness"] = 5.1181
            return reply
        with patch.object(self.model, "end", keep_quantised_frame), patch.object(self.model, "request", quantised_readback):
            output, code = self.run_check()
        self.assertEqual(code, 0, output)
        # Attempt two starts from the first attempt's retained neutral frame.
        self.assertEqual([s["behavior"] for s in output["steps"] if s["step"] == "end-state"],
                         ["keeps-last-frame", "reverts-to-pre-stream"])

    def test_shared_tolerance_keeps_exact_power_and_bounded_colour(self):
        expected = dict(on=True, brightness=10, xy=dict(x=.31, y=.33), ct=300)
        self.assertTrue(check.state_matches(dict(on=True, brightness=11, xy=dict(x=.3199, y=.33), ct=302), expected))
        for delta in (dict(on=False), dict(on=1), dict(brightness=11.01), dict(brightness=float("nan")),
                      dict(xy=dict(x=.318, y=.338)), dict(xy=dict(x=.3201, y=.33)),
                      dict(xy={}), dict(ct=303), dict(ct=None)):
            with self.subTest(delta=delta):
                self.assertFalse(check.state_matches(dict(expected, **delta), expected))
        self.assertFalse(check.state_matches((expected,), (expected, expected)))


class Loopback(Fixture, unittest.TestCase):
    def test_identify_masked_channels_reach_real_codec_and_close_once(self):
        library = hue_dtls.OpenSSL.load()
        if library is None:
            self.skipTest("OpenSSL 3 unavailable")
        self.identify()
        original_socket, frames, clients, notifications = socket.socket, [], [], []
        class LoopbackSocket(original_socket):
            def connect(self, address):
                if address[0] != "127.0.0.1":
                    raise AssertionError("non-loopback socket forbidden")
                return super().connect(address)
            def bind(self, address):
                if address[0] != "127.0.0.1":
                    raise AssertionError("non-loopback bind forbidden")
                return super().bind(address)
        class RealLibrary:
            def connect(inner, *args, **kwargs):
                server = dtls_server(self)
                process, port = server.__enter__()
                self.addCleanup(server.__exit__, None, None, None)
                client = library.connect(args[0], port, *args[2:], **kwargs)
                write, close, shutdown = client.write, client.close, library.SSL_shutdown
                class Proxy:
                    def __getattr__(inner, name):
                        return getattr(library, name)
                    def SSL_shutdown(inner, ssl):
                        notifications.append(True)
                        return shutdown(ssl)
                client._lib = Proxy()
                def send(frame, **kw):
                    write(frame, **kw)
                    frames.append((self.model.clock().mono, frame))
                def finish():
                    if client._ssl is not None:
                        receive(self, process, b"".join(frame for at, frame in frames))
                        close()
                        self.model.end(False)
                client.write, client.close = send, finish
                clients.append(client)
                return client
        self.library = RealLibrary()
        with patch.object(socket, "socket", LoopbackSocket), \
                patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS forbidden")):
            output, code = self.run_check()
        self.assertEqual((code, output["verdict"]), (0, "passed"), output)
        self.assertEqual(len(clients), 1)
        self.assertIsNone(clients[0]._ssl)
        self.assertEqual(notifications, [True])
        expected = dict((local, wire) for wire, local in self.model.binding.channels)
        self.assertEqual(len(frames), len(self.model.binding.strip_order))
        for (at, frame), channel in zip(frames, self.model.binding.strip_order):
            lit = [(wire, (r, g, b)) for wire, r, g, b in struct.iter_unpack("!BHHH", frame[52:]) if r or g or b]
            self.assertEqual(lit, [(expected[channel], hue_dtls.rgb16(dict(hue=0, sat=0), 10))])
            self.assertLessEqual(at, self.model.ends[0][1])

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
