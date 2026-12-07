"""OPS-805: deterministic controller/MQTT tests and loopback-only HTTP checks."""
import base64
import contextlib
import hashlib
import http.client
import importlib.util
import io
import itertools
import json
import math
import os
from pathlib import Path
from copy import deepcopy
from datetime import date, datetime, timezone
from html.parser import HTMLParser
import queue
import socket
import struct
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("farbspiel", ROOT / "service/farbspiel.py")
f = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(f)
FIXTURE = b'<!doctype html><title>Farbspiel</title><style>body{color:red}</style><script>void 0;</script>'
SCENE = b'export function createLampScene() {}'
BUNDLE_SPEC = importlib.util.spec_from_file_location("bundle_check", ROOT / "service/farbspiel-bundle-check.py")
bundle_check = importlib.util.module_from_spec(BUNDLE_SPEC)
BUNDLE_SPEC.loader.exec_module(bundle_check)

# Each form is also appended to the real pinned bundle during the fix gate.
FORBIDDEN_BUNDLE_FORMS = (
    b'import(name)', b'import ("./" + name)',
    b'eval("x")', b'eval ("x")', b'(0,eval)(code)', b'(0, eval) (code)',
    b'new Function("x")', b'new Function ("x")', b'Function("x")', b'Function ("x")',
    b'fetch("//example.invalid/a")', b'fetch("https:example.invalid/a")',
    b'fetch("/" + name)', b'fetch (target)',
    b'new XMLHttpRequest()', b'new WebSocket(target)', b'new EventSource(target)',
    b'new Worker(target)', b'new SharedWorker(target)', b'importScripts(target)',
    b'navigator.sendBeacon(target, data)', b'new RTCPeerConnection()',
    b'const url="//example.invalid/a"', b"const url='//example.invalid/a'",
    b'const url=`//example.invalid/a`', b'const url="https:example.invalid/a"',
    b'const url="http:example.invalid/a"', b'const url="HTTPS:example.invalid/a"',
    b'const url="https://example.invalid/a"', b'const url="http://example.invalid/a"',
    b'const url="ws://example.invalid/a"', b'const url="wss://example.invalid/a"',
    b'new WebSocket("ws://example.invalid/a")', b'new WebSocket("wss://example.invalid/a")',
    b'fetch("http://www.w3.org/1999/xhtml")', b'fetch("http://www.w3.org/1999/xhtml/extra")',
    b'const url="http://www.w3.org/1999/xhtml"',
    b'document.createElementNS("http://www.w3.org/1999/xhtml/extra","canvas")',
    b'other.createElementNS("http://www.w3.org/1999/xhtml","canvas")',
)


def play_settings(program="rainbow", **values):
    return f.selected_settings(program, **values)


def sent_pair(up, down, **values):
    defaults = play_settings(**values)
    return dict(up=up, down=down, **{key: defaults[key] for key in f.SENT_FIELDS})


class LegacyPayloadTests(unittest.TestCase):
    def test_golden_counts_separate_formatting_noise_and_behaviour(self):
        spec = importlib.util.spec_from_file_location("capture", ROOT / "scripts/capture-v2-goldens.py")
        capture = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(capture)
        same = capture.fields({"sat":100}, {"sat":100})
        formatting = capture.fields({"sat":100}, {"sat":100.0})
        noise = capture.fields({"sat":43.33333333333333}, {"sat":43.333333333333336})
        changed = capture.fields({"hue":35}, {"hue":120}, scene="party")
        self.assertEqual([ch["category"] for ch in formatting], ["representation"])
        self.assertEqual([ch["category"] for ch in noise], ["float-noise"])
        self.assertIn("arithmetic noise", noise[0]["reason"])
        self.assertEqual(capture.counts([same,formatting,noise,formatting+noise,changed,changed+noise]),
                         dict(changed=2,unchanged=4,identical=1,representation_only=1,float_noise_only=2))
        manifest = json.loads((ROOT / "tests/fixtures/payloads-v2.json").read_text())
        self.assertIn("3dec335", manifest["provenance"]["v2"])
        # To update these pins after an intentional edit, first run
        # `python3 -B scripts/capture-v2-goldens.py` in a scratch copy and review
        # every case, summary, vector and scheduler diff. If behaviour is
        # unchanged, rehash each EXISTING v2_source_sha256 path with
        # hashlib.sha256((ROOT/path).read_bytes()).hexdigest(), updating only
        # those values. Preserve capture_v2_source_sha256 and the old fixtures
        # as historical evidence; never accept changed payloads by hash alone.
        for path, digest in manifest["provenance"]["v2_source_sha256"].items():
            self.assertEqual(hashlib.sha256((ROOT/path).read_bytes()).hexdigest(), digest)
        for pid, summary in manifest["summaries"].items():
            rows = [r for r in manifest["cases"] if r["section"]=="legacy-756" and r["settings"]["program"]==pid]
            classification = capture.counts([r["changes"] for r in rows])
            self.assertEqual(classification,summary["pair_classification"])
            self.assertEqual(classification["changed"],summary["changed_pairs"])
            self.assertEqual(classification["unchanged"],summary["unchanged_pairs"])
            self.assertEqual(sum(classification[k] for k in ("changed","identical","representation_only","float_noise_only")),189)

    def test_rounding_at_hue_wrap_sends_zero_in_payload_and_snapshot(self):
        # These phases previously rounded to 360.0; the contract requires < 360.
        for program, phase in (("rainbow", .8749), ("sunset", .0747)):
            with self.subTest(program=program), tempfile.TemporaryDirectory() as directory:
                settings = play_settings(program=program, round=8, offset=0)
                payloads = f.step_payloads(settings, phase)
                self.assertEqual([p["color"]["hue"] for p in payloads.values()], [0.0, 0.0])
                clock = Clock()
                client = Client(clock)
                controller = f.Controller(client, directory, clock)
                controller.connection(True)
                controller.configure(dict(settings, contract_version=2))
                controller.phase = phase
                controller.start()
                controller.tick()
                for lamp in f.TOPICS:
                    self.assertEqual(controller.status()["now"]["sent"][lamp], f.hs(0.0))

    def test_payload_bytes_captured_before_catalogue_refactor(self):
        # Original static evidence is retained; v2 is re-captured independently.
        baseline = json.loads((ROOT / "tests/fixtures/payloads-v1_1.json").read_text())
        capture = json.loads((ROOT / "tests/fixtures/payloads-v2.json").read_text())
        old_digests = {'rainbow': '95aa5c5bcb0d18ea14521b56ffffc7d1dcdec6f505211218e8f1d02360d9e73c', 'sunset': '00efb64e39691802e31ff802589194565e9dca1a2ad7f60e0a1f111eb75dee25', 'sea': 'd5bf3585bb4ebb1c674e3ac217db1854897309e54ac3dc1edb2e15f18e9c0632', 'party': '1d58578bb1e42b43b5a6adf30fe09ce724ab1654f9a3a7e6725c5784fb7a6741'}
        for pid, old_digest in old_digests.items():
            previous = [r["payloads"] for r in baseline["cases"] if r["settings"]["program"] == pid]
            self.assertEqual(len(previous), 189)
            self.assertEqual(hashlib.sha256(json.dumps(previous).encode()).hexdigest(), old_digest)
            rows = [r for r in capture["cases"] if r["section"] == "legacy-756" and r["settings"]["program"] == pid]
            current = [f.step_payloads(r["settings"], r["phase"]) for r in rows]
            self.assertEqual(current, [r["new"] for r in rows])
            self.assertEqual(hashlib.sha256(json.dumps(current).encode()).hexdigest(), capture["summaries"][pid]["new_sha256"])


class CatalogueTests(unittest.TestCase):
    def test_exact_catalogue_order_and_contract(self):
        programs = f.catalogue(datetime(2026, 12, 5, tzinfo=timezone.utc).timestamp())
        self.assertEqual([p["id"] for p in programs], [
            "krampus", "nikolaus", "advent", "christmas", "silent-night", "new-year", "winter",
            "carnival", "valentine", "easter", "halloween", "austria", "birthday", "relax", "read",
            "concentrate", "energize", "nightlight", "dinner", "cosy", "romance", "movie",
            "northern-lights", "forest", "dawn", "fireplace", "sea", "sunset", "rainbow", "party", "disco"])
        self.assertEqual([sum(p["group"] == group for p in programs)
                          for group in ("season", "mood", "nature", "colour")], [13, 9, 6, 3])
        self.assertTrue(f.valid_programs(programs))
        for p in programs:
            self.assertEqual(set(p), {"id", "names", "group", "kind", "colours", "tempo", "bri", "season", "transition", "plays", "direction", "edited", "targets"})
            self.assertEqual(set(p["names"]), {"en", "de"})
            for name in p["names"].values():
                self.assertIsInstance(name, str)
                self.assertTrue(1 <= len(name) <= 32)
                self.assertFalse(any(ord(c) < 32 or ord(c) == 127 for c in name))
            self.assertNotIn("hues", p)
            self.assertTrue(f.valid_settings({"program": p["id"]}))
        for pid in ("", "unknown", "RAINBOW", None, 1, [], {}):
            self.assertFalse(f.valid_settings({"program": pid}))
        self.assertEqual(f.PROGRAM_BY_ID["rainbow"]["colours"], [dict(f.hs(h), position=k/4) for k,h in enumerate((0,90,180,270))])
        self.assertIsNone(next(p for p in programs if p["id"] == "birthday")["season"])

    def test_exact_english_and_german_names(self):
        english = ["Krampus", "Nikolaus", "Advent", "Christmas", "Silent night", "New Year's Eve",
                   "Winter", "Carnival", "Valentine's", "Easter", "Halloween", "Austria", "Birthday",
                   "Relax", "Read", "Concentrate", "Energize", "Nightlight", "Dinner", "Cosy", "Romance",
                   "Movie night", "Northern lights", "Forest", "Dawn", "Fireplace", "Sea", "Sunset",
                   "Rainbow", "Party", "Disco"]
        german = ["Krampus", "Nikolaus", "Advent", "Weihnachten", "Stille Nacht", "Silvester", "Winter",
                  "Fasching", "Valentinstag", "Ostern", "Halloween", "Nationalfeiertag", "Geburtstag",
                  "Entspannen", "Lesen", "Konzentrieren", "Energie", "Nachtlicht", "Abendessen",
                  "Gemütlich", "Romantik", "Kinoabend", "Nordlicht", "Wald", "Morgenrot", "Kaminfeuer",
                  "Meer", "Sonnenuntergang", "Regenbogen", "Party", "Disco"]
        self.assertEqual([p["names"] for p in f.PROGRAMS],
                         [dict(en=en, de=de) for en, de in zip(english, german)])
        copy = f.catalogue(0)
        copy[0]["names"]["de"] = "Changed"
        self.assertEqual(f.PROGRAMS[0]["names"]["de"], "Krampus")

    def test_names_require_exact_languages_and_valid_strings(self):
        base = f.PROGRAM_BY_ID["rainbow"]
        for names in (None, "Rainbow", [], {}, {"en": "Rainbow"}, {"de": "Regenbogen"},
                      {"en": "Rainbow", "de": "Regenbogen", "fr": "Arc"}):
            with self.subTest(names=names):
                self.assertFalse(f.valid_programs([dict(base, names=names)]))
        for language in ("en", "de"):
            for value in ("", "a" * 33, 1, None, True, [], {},
                          *("a" + chr(n) for n in (*range(32), 127))):
                with self.subTest(language=language, value=value):
                    self.assertFalse(f.valid_programs([dict(base, names=dict(base["names"], **{language: value}))]))
            for value in ("ä", "ä" * 32):
                self.assertTrue(f.valid_programs([dict(base, names=dict(base["names"], **{language: value}))]))
        legacy = dict(base, name="Rainbow")
        del legacy["names"]
        self.assertFalse(f.valid_programs([legacy]))

    def test_colour_forms_and_bounds(self):
        for colour in ({"hue": 0, "sat": 0}, {"hue": 720, "sat": 100}, {"hue": .1, "sat": .5},
                       {"ct": 153}, {"ct": 500}):
            self.assertTrue(f.valid_colour(colour))
        for colour in ({}, [], None, {"ct": 152}, {"ct": 501}, {"ct": 200.0}, {"ct": True},
                       {"hue": 0}, {"hue": -1, "sat": 100}, {"hue": 721, "sat": 100},
                       {"hue": 0, "sat": -1}, {"hue": 0, "sat": 101}, {"hue": True, "sat": 100},
                       {"hue": float("nan"), "sat": 100}, {"hue": float("inf"), "sat": 100},
                       {"hue": 1, "sat": 100, "ct": 200}, {"ct": 200, "extra": 1}):
            with self.subTest(colour=colour):
                self.assertFalse(f.valid_colour(colour))

    def test_contract_rejects_each_invalid_field(self):
        base = deepcopy(f.PROGRAM_BY_ID["rainbow"])
        for key, values in {
            "id": ("", "A", "a" * 25, "two words", 1),
            "names": ("", {}, {"en": "Rainbow"}, {"de": "Regenbogen"}),
            "group": ("unknown", None), "kind": ("unknown", None),
            "colours": ([], [f.hs(0)], [f.hs(0)] * 3, [{"ct": 200}, {"ct": 300}], None),
            "tempo": (None, 1, 3601, 8.0, True), "bri": (0, 101, 5.0, True),
            "season": ({}, {"from": "2026-02-30", "to": "2026-03-01"},
                       {"from": "2026-1-01", "to": "2026-01-02"},
                       {"from": "2026-01-02", "to": "2026-01-01"},
                       {"from": "2026-01-01", "to": "2026-04-04"},
                       {"from": "2026-01-01", "to": "2026-01-01", "extra": 1}),
        }.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    self.assertFalse(f.valid_programs([dict(base, **{key: value})]))
        for key in base:
            changed = base.copy()
            del changed[key]
            self.assertFalse(f.valid_programs([changed]))
        for value in (None, {}, [base] * 64, [base, base], [dict(base, extra=1)],
                      [base, f.PROGRAM_BY_ID["relax"]]):
            self.assertFalse(f.valid_programs(value))
        self.assertTrue(f.valid_programs([]))
        for length in (1,9):
            stops = [dict(f.hs(0), position=k/10) for k in range(length)]
            self.assertFalse(f.valid_programs([dict(base, colours=stops)]))
        for length in (2,8):
            stops = [dict(f.hs(0), position=k/10) for k in range(length)]
            self.assertTrue(f.valid_programs([dict(base, colours=stops)]))
        mixed = [dict(f.hs(0), position=0), {"ct":200,"position":.5}]
        self.assertTrue(f.valid_programs([dict(base, colours=mixed)]))
        self.assertTrue(f.valid_programs([dict(base, kind="still", tempo=None, transition=0, colours=[f.hs(0),{"ct":200}])]))
        self.assertFalse(f.valid_programs([dict(base, kind="still")]))
        self.assertTrue(f.valid_programs([dict(base, tempo=2, bri=1, season={"from":"2026-01-01","to":"2026-04-03"})]))
        self.assertTrue(f.valid_programs([dict(base, tempo=3600, bri=100)]))

    def test_movable_feasts_2026_to_2028(self):
        for year, sunday, ash in ((2026, "2026-04-05", "2026-02-18"),
                                  (2027, "2027-03-28", "2027-02-10"),
                                  (2028, "2028-04-16", "2028-03-01")):
            with self.subTest(year=year):
                self.assertEqual(f.easter(year).isoformat(), sunday)
                day = date.fromisoformat(sunday)
                self.assertEqual((day - f.timedelta(days=46)).isoformat(), ash)
                self.assertEqual(f.season_occurrence("easter", date(year, 1, 1)),
                                 {"from": (day - f.timedelta(days=2)).isoformat(),
                                  "to": (day + f.timedelta(days=1)).isoformat()})
                ash_day = date.fromisoformat(ash)
                self.assertEqual(f.season_occurrence("carnival", date(year, 1, 1)),
                                 {"from": (ash_day - f.timedelta(days=7)).isoformat(),
                                  "to": (ash_day - f.timedelta(days=1)).isoformat()})

    def test_occurrences_inclusive_and_year_wrap(self):
        for today, pid, first, last in (
                ("2026-12-05", "winter", "2026-12-01", "2027-02-28"),
                ("2027-01-01", "winter", "2026-12-01", "2027-02-28"),
                ("2027-02-28", "winter", "2026-12-01", "2027-02-28"),
                ("2027-03-01", "winter", "2027-12-01", "2028-02-28"),
                ("2026-12-05", "new-year", "2026-12-31", "2027-01-01"),
                ("2027-01-01", "new-year", "2026-12-31", "2027-01-01"),
                ("2027-01-02", "new-year", "2027-12-31", "2028-01-01"),
                ("2026-12-05", "krampus", "2026-12-05", "2026-12-05"),
                ("2026-12-06", "krampus", "2027-12-05", "2027-12-05"),
                ("2026-04-06", "easter", "2026-04-03", "2026-04-06"),
                ("2026-04-07", "easter", "2027-03-26", "2027-03-29")):
            with self.subTest(today=today, pid=pid):
                self.assertEqual(f.season_occurrence(pid, date.fromisoformat(today)), {"from": first, "to": last})
        for pid in ("birthday", "sea", "relax"):
            self.assertIsNone(f.season_occurrence(pid, date(2026, 12, 5)))
        # 23:30 UTC is already the next day in Vienna, including the summer offset.
        for stamp, pid in (("2026-12-05T23:30:00+00:00", "krampus"),
                           ("2026-10-25T23:30:00+00:00", "austria")):
            program = next(p for p in f.catalogue(datetime.fromisoformat(stamp).timestamp()) if p["id"] == pid)
            self.assertEqual(program["season"]["from"], "2027-12-05" if pid == "krampus" else "2026-10-26")
        programs = f.catalogue(0)
        programs[0]["colours"][0]["hue"] = 720
        self.assertEqual(f.PROGRAMS[0]["colours"][0]["hue"], 0)


class BundleTests(unittest.TestCase):
    def test_page_script_extraction_and_command(self):
        page = (ROOT / "service/farbspiel-page.html").read_bytes()
        script = bundle_check.page_script(page)
        self.assertIn(b"function stopForV3()", script)
        result = subprocess.run([sys.executable, str(ROOT / "service/farbspiel-bundle-check.py"),
                                 "--page", str(ROOT / "service/farbspiel-page.html")],
                                capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, script)
        for invalid in (b"<title>none</title>", b"<script></script><script></script>",
                        b'<script src="/scene.js"></script>'):
            with self.subTest(page=invalid), self.assertRaises(ValueError):
                bundle_check.page_script(invalid)

    def check(self, body=SCENE, **output):
        metadata = {"outputs": {"scene.js": dict(bytes=len(body), imports=[], exports=["createLampScene"])}}
        metadata["outputs"]["scene.js"].update(output)
        bundle_check.check_bundle(body, metadata)

    def test_self_contained_module_and_namespace(self):
        self.check()
        self.check(SCENE + b';document.createElementNS("http://www.w3.org/1999/xhtml","canvas");')
        self.check(SCENE + b";document.createElementNS('http://www.w3.org/1999/xhtml','canvas');")

    def test_minified_ws_case_labels_are_not_urls(self):
        self.check(SCENE + b';switch(e){case ws:case Ws:break}')

    def test_command_checks_fixed_build_directory_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for body, accepted in ((SCENE, True), (SCENE + b';fetch(target)', False)):
                (root / "bundle.js").write_bytes(body)
                (root / "meta.json").write_text(json.dumps({
                    "outputs": {"bundle.js": dict(bytes=len(body), imports=[], exports=["createLampScene"])},
                }))
                result = subprocess.run([sys.executable, str(ROOT / "service/farbspiel-bundle-check.py")],
                                        cwd=root, capture_output=True, text=True)
                self.assertEqual(result.returncode == 0, accepted, result.stderr)

    def test_import_statements_dynamic_imports_and_require_fail(self):
        for kind, body in (("import-statement", b'import {x} from "three";'),
                           ("dynamic-import", b'import("three");'),
                           ("require-call", b'require("three");')):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                self.check(body + SCENE, imports=[dict(path="three", kind=kind, external=True)])

    def test_computed_import_codegen_network_primitives_and_urls_without_metadata_edges_fail(self):
        for statement in FORBIDDEN_BUNDLE_FORMS:
            with self.subTest(statement=statement), self.assertRaises(ValueError):
                self.check(SCENE + b';' + statement)

    def test_size_boundaries_and_empty_bundle(self):
        self.check(SCENE.ljust(1536 * 1024, b' '))
        for body in (b'', SCENE.ljust(1536 * 1024 + 1, b' ')):
            with self.subTest(size=len(body)), self.assertRaises(ValueError):
                self.check(body)

    def test_missing_export_stale_metadata_and_multiple_outputs_fail(self):
        for output in (dict(exports=[]), dict(bytes=0)):
            with self.subTest(output=output), self.assertRaises(ValueError):
                self.check(**output)
        for outputs in ({}, {"a": {}, "b": {}}):
            with self.subTest(outputs=outputs), self.assertRaises(ValueError):
                bundle_check.check_bundle(SCENE, dict(outputs=outputs))


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def time(self):
        return 1796125200.0 + self.now

    def advance(self, seconds):
        self.now += seconds


class Receipt:
    rc = 0
    ready = True

    def is_published(self):
        return self.ready

    def wait_for_publish(self, timeout):
        self.waited = timeout


class Client:
    def __init__(self, clock):
        self.clock, self.sent = clock, []
        self.controller = None
        self.hook = None
        self.receipt = Receipt()

    def publish(self, topic, payload, qos, retain):
        if self.controller:
            assert self.controller.lock.acquire(blocking=False), "publish under controller lock"
            self.controller.lock.release()
        assert qos == 0 and retain is False
        self.sent.append((self.clock.monotonic(), topic, json.loads(payload)))
        if self.hook:
            self.hook()
        return self.receipt


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.clock = Clock()
        self.client = Client(self.clock)
        self.c = f.Controller(self.client, self.root, self.clock)
        self.client.controller = self.c
        self.c.connection(True)

    def advance(self, seconds):
        self.clock.advance(seconds)
        self.c.tick()

    def play(self):
        self.c.start()
        self.c.tick()
        self.client.sent.clear()

    def command(self, value, lamp="up", suffix="", retained=False):
        payload = value if isinstance(value, bytes) else json.dumps(value).encode()
        self.c.message(f.TOPICS[lamp] + "/set" + suffix, payload, retained)

    def payloads(self):
        return [entry[2] for entry in self.client.sent]

    def test_every_scene_first_two_steps_and_still_one_shot(self):
        captures = json.loads((ROOT / "tests/fixtures/payloads-v2.json").read_text())["first_two_steps"]
        expected = {}
        for pid, row in captures.items():
            payloads = [x["payload"] for x in row["new"]]
            expected[pid] = [tuple(dict(ct=p["color_temp"]) if "color_temp" in p else f.hs(p["color"]["hue"],p["color"]["saturation"])
                                   for p in payloads[i:i+2]) for i in range(0,len(payloads),2)]
        self.assertEqual(set(expected), set(f.PROGRAM_BY_ID))
        for pid, pairs in expected.items():
            with self.subTest(program=pid), tempfile.TemporaryDirectory() as directory:
                clock = Clock()
                client = Client(clock)
                controller = f.Controller(client, directory, clock)
                client.controller = controller
                controller.connection(True)
                controller.configure(dict(program=pid, round=24, offset=180, brightness=37, duration=0))
                self.assertIsNone(controller.start()["now"]["sent"])
                scene = f.PROGRAM_BY_ID[pid]
                for index, pair in enumerate(pairs):
                    if index:
                        clock.advance(controller.next_step-clock.now)
                    controller.tick()
                    self.assertEqual(len(client.sent), (index + 1) * 2)
                    snapshot = controller.status()["now"]["sent"]
                    self.assertEqual(set(snapshot), {"up", "down", *f.SENT_FIELDS})
                    for lamp, want, (_, topic, payload) in zip(f.TOPICS, pair, client.sent[-2:]):
                        self.assertEqual(topic, f.TOPICS[lamp] + "/set")
                        self.assertEqual(payload["state"], "ON")
                        self.assertEqual(payload["brightness"], 94)
                        self.assertEqual(payload["transition"], captures[pid]["new"][index*2]["payload"]["transition"])
                        if "ct" in want:
                            self.assertEqual(set(payload), {"state", "brightness", "transition", "color_temp"})
                            self.assertEqual(payload["color_temp"], want["ct"])
                            self.assertIs(type(payload["color_temp"]), int)
                            self.assertEqual(snapshot[lamp], want)
                        else:
                            self.assertEqual(set(payload), {"state", "brightness", "transition", "color"})
                            self.assertEqual(set(payload["color"]), {"hue", "saturation"})
                            self.assertEqual(payload["color"]["hue"], want["hue"])
                            self.assertAlmostEqual(payload["color"]["saturation"], want["sat"])
                            self.assertEqual(snapshot[lamp], f.hs(payload["color"]["hue"], payload["color"]["saturation"]))
                if scene["kind"] == "still":
                    self.assertIsNone(controller.status()["now"]["interval"])
                    controller.tick()  # Drain the ready receipt without another send.
                    self.assertIsNone(controller._wait_timeout())
                    for seconds in (1, 24, 300, 3600):
                        clock.advance(seconds)
                        controller.tick()
                    self.assertEqual(len(client.sent), 2)
                    controller.configure({})
                    controller.tick()
                    self.assertEqual(len(client.sent), 2)
                    controller.configure({"brightness": 38})
                    controller.tick()
                    self.assertEqual(len(client.sent), 4)
                    self.assertEqual(client.sent[-1][2]["brightness"], 97)

    def test_still_end_foreign_reconnect_and_ignored_controls(self):
        for offset in (0, 90, 180):
            for seconds in (8, 300):
                settings = play_settings(program="nightlight", round=seconds, offset=offset)
                self.assertEqual(f.step_payloads(settings, .75), f.step_payloads(dict(settings, round=48, offset=0), 0))
        self.c.configure(dict(program="nightlight", duration=15))
        self.play()
        self.advance(1)
        self.assertEqual(self.payloads(), [])
        self.c.connection(False)
        self.advance(2)
        self.c.connection(True)
        self.c.tick()
        self.assertEqual(len(self.payloads()), 2)
        self.assertEqual(self.c.status()["now"]["sent"]["up"], {"ct": 500})
        self.client.sent.clear()
        self.command({"color_temp": 300})
        self.advance(.5)
        self.assertFalse(self.c.status()["running"])
        self.assertIsNone(self.c.status()["now"]["sent"])
        self.assertEqual(self.payloads(), [])
        self.play()
        self.advance(900)
        self.assertEqual(self.payloads(), [f.LOOKS["warm"]] * 2)
        self.assertEqual(self.c.status()["last_end"]["reason"], "timer")
        self.advance(1)
        self.c.configure(dict(program="relax", duration=0))
        self.play()
        self.c.shutdown()
        self.advance(1)  # Respect the look floor after the timer repeat.
        self.assertEqual(self.payloads(), [f.LOOKS["warm"]] * 2)
        self.assertEqual(self.c.status()["last_end"]["reason"], "shutdown")

    def test_still_retries_only_the_failed_or_unconfirmed_lamp(self):
        for lamp in f.TOPICS:
            for failure in ("rc", "exception", "missing", "unconfirmed", "receipt-error"):
                with self.subTest(lamp=lamp, failure=failure), tempfile.TemporaryDirectory() as directory:
                    clock = Clock()
                    client = Client(clock)
                    controller = f.Controller(client, directory, clock)
                    client.controller = controller
                    controller.connection(True)
                    controller.configure(dict(program="dinner", duration=0))
                    publish, failed = client.publish, False
                    unconfirmed = Receipt()
                    unconfirmed.ready = False

                    def check_receipt():
                        self.assertTrue(controller.lock.acquire(blocking=False), "receipt inspection under lock")
                        controller.lock.release()
                        raise RuntimeError("fixture failure")

                    def fail_once(topic, *args, **kwargs):
                        nonlocal failed
                        receipt = publish(topic, *args, **kwargs)
                        if topic == f.TOPICS[lamp] + "/set" and not failed:
                            failed = True
                            if failure == "exception":
                                raise RuntimeError("fixture failure")
                            return {"rc": SimpleNamespace(rc=4), "missing": None,
                                    "unconfirmed": unconfirmed,
                                    "receipt-error": SimpleNamespace(rc=0, is_published=check_receipt)}[failure]
                        return receipt

                    with mock.patch.object(client, "publish", side_effect=fail_once), contextlib.redirect_stderr(io.StringIO()):
                        controller.start()
                        controller.tick()
                        self.assertEqual(len(client.sent), 2)
                        self.assertIsNone(controller.status()["now"]["sent"])
                        self.assertTrue(0 < controller._wait_timeout() <= 2)
                        clock.advance(1.999)
                        controller.tick()
                        self.assertEqual(len(client.sent), 2)
                        clock.advance(.001)
                        controller.tick()
                    self.assertEqual(len(client.sent), 3)
                    self.assertEqual(client.sent[-1][1], f.TOPICS[lamp] + "/set")
                    self.assertEqual(controller.status()["now"]["sent"],
                                     sent_pair(up={"ct": 415}, down=f.hs(32, 60), program="dinner",
                                          round=48, brightness=80, offset=0))
                    self.assertIsNone(controller._wait_timeout())
                    clock.advance(5000)
                    controller.tick()
                    self.assertEqual(len(client.sent), 3)

    def test_still_receipt_inspection_error_is_dropped_until_retry(self):
        self.c.configure(dict(program="dinner", duration=0))
        inspect = mock.Mock(side_effect=RuntimeError("fixture failure"))
        broken = SimpleNamespace(rc=0, is_published=inspect)
        publish = self.client.publish
        failed = False

        def fail_once(topic, *args, **kwargs):
            nonlocal failed
            receipt = publish(topic, *args, **kwargs)
            if topic == f.TOPICS["down"] + "/set" and not failed:
                failed = True
                return broken
            return receipt

        with mock.patch.object(self.client, "publish", side_effect=fail_once), mock.patch.object(f, "log") as log:
            self.c.start()
            self.c.tick()
            inspect.assert_called_once_with()
            log.assert_called_once_with("farbspiel: MQTT publish failed")
            for _ in range(39):
                self.advance(.05)
            inspect.assert_called_once_with()
            log.assert_called_once_with("farbspiel: MQTT publish failed")
            self.assertEqual(self.c.still_step["receipts"], {})
            self.assertEqual(len(self.client.sent), 2)
            self.assertIsNone(self.c.status()["now"]["sent"])
            self.advance(.05)
            inspect.assert_called_once_with()
            log.assert_called_once_with("farbspiel: MQTT publish failed")
        self.assertEqual(len(self.client.sent), 3)
        self.assertEqual(self.client.sent[-1][1], f.TOPICS["down"] + "/set")
        self.assertEqual(self.c.status()["now"]["sent"]["program"], "dinner")
        self.assertIsNone(self.c._wait_timeout())

    def test_still_retry_backoff_is_bounded_and_stops_after_recovery(self):
        self.c.configure(dict(program="nightlight", duration=0))
        publish = self.client.publish
        failing = True

        def partial(topic, *args, **kwargs):
            receipt = publish(topic, *args, **kwargs)
            return SimpleNamespace(rc=4) if failing and topic == f.TOPICS["down"] + "/set" else receipt

        with mock.patch.object(self.client, "publish", side_effect=partial):
            self.c.start()
            self.c.tick()
            for delay in (2, 5, 10, 30, 30):
                count = len(self.client.sent)
                self.assertAlmostEqual(self.c._wait_timeout(), delay)
                self.advance(delay - .001)
                self.assertEqual(len(self.client.sent), count)
                self.advance(.001)
                self.assertEqual(len(self.client.sent), count + 1)
                self.assertIsNone(self.c.status()["now"]["sent"])
            attempts = [at for at, topic, _ in self.client.sent if topic == f.TOPICS["down"] + "/set"]
            self.assertEqual(len(attempts), 6)
            for actual, expected in zip(attempts, (0, 2, 7, 17, 47, 77)):
                self.assertAlmostEqual(actual, expected)
            failing = False
            self.advance(30)
        self.assertEqual(self.c.status()["now"]["sent"]["down"], f.hs(30, 90))
        self.assertEqual(sum(topic == f.TOPICS["up"] + "/set" for _, topic, _ in self.client.sent), 1)
        self.assertIsNone(self.c._wait_timeout())

    def test_still_late_receipt_confirms_without_a_duplicate_send(self):
        self.c.configure(dict(program="read", duration=0))
        self.client.receipt.ready = False
        self.c.start()
        self.c.tick()
        self.assertIsNone(self.c.status()["now"]["sent"])
        self.assertAlmostEqual(self.c._wait_timeout(), .05)
        self.advance(1)
        self.assertEqual(len(self.client.sent), 2)
        self.client.receipt.ready = True
        self.advance(.1)
        self.assertEqual(self.c.status()["now"]["sent"]["up"], {"ct": 250})
        self.advance(50)
        self.assertEqual(len(self.client.sent), 2)
        self.assertIsNone(self.c._wait_timeout())

    def test_still_stuck_receipts_keep_retrying_while_connected(self):
        self.c.configure(dict(program="read", duration=0))
        self.client.receipt.ready = False
        self.c.start()
        self.c.tick()
        for delay in (2, 5, 10, 30, 30):
            self.advance(delay)
        self.assertEqual([at for at, topic, _ in self.client.sent if topic == f.TOPICS["up"] + "/set"],
                         [0, 2, 7, 17, 47, 77])
        self.assertIsNone(self.c.status()["now"]["sent"])
        self.assertEqual(len(self.c.still_step["receipts"]), 2)
        self.client.receipt.ready = True
        self.c.tick()
        self.assertIsNotNone(self.c.status()["now"]["sent"])
        self.assertIsNone(self.c._wait_timeout())

    def test_still_retry_cancellation_and_reconnect_drop_old_receipts(self):
        for action in ("stop", "foreign", "timer", "shutdown", "disconnect"):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as directory:
                clock = Clock()
                client = Client(clock)
                controller = f.Controller(client, directory, clock)
                client.controller = controller
                controller.connection(True)
                controller.configure(dict(program="nightlight", duration=15 if action == "timer" else 0))
                client.receipt.ready = False
                controller.start()
                controller.tick()
                original_payloads = [payload for _, _, payload in client.sent]
                client.sent.clear()
                if action == "stop":
                    controller.stop("off")
                elif action == "foreign":
                    controller.message(f.TOPICS["up"] + "/set", b'{"color_temp":300}')
                elif action == "timer":
                    clock.advance(900)
                elif action == "shutdown":
                    controller.shutdown()
                else:
                    controller.connection(False)
                client.receipt.ready = True
                controller.tick()
                clock.advance(60)
                controller.tick()
                self.assertIsNone(controller.status()["now"]["sent"])
                self.assertIsNone(controller.still_step)
                self.assertFalse(any(payload in original_payloads for _, _, payload in client.sent))
                if action == "disconnect":
                    client.sent.clear()
                    controller.connection(True)
                    controller.tick()
                    self.assertEqual(len(client.sent), 2)
                    self.assertEqual(controller.status()["now"]["sent"]["up"], {"ct": 500})

    def test_still_settings_change_between_handoffs_discards_partial_snapshot(self):
        self.c.configure(dict(program="dinner", duration=0))
        changes = dict(program="nightlight", brightness=10, round=300, offset=180)

        def configure():
            self.client.hook = None
            self.c.configure(changes)

        self.client.hook = configure
        self.c.start()
        self.c.tick()
        self.assertIsNone(self.c.status()["now"]["sent"])
        self.advance(1)
        snapshot = self.c.status()["now"]["sent"]
        self.assertEqual(snapshot, sent_pair(up={"ct": 500}, down=f.hs(30, 90), **changes))
        self.assertEqual([p["brightness"] for p in self.payloads()[-2:]], [25, 25])
        self.advance(60)
        self.assertEqual(len(self.client.sent), 4)
        self.assertEqual(self.c.status()["now"]["sent"], snapshot)

    def test_still_unconfirmed_snapshot_cannot_replace_new_settings(self):
        self.c.configure(dict(program="dinner", duration=0))
        old_receipt = self.client.receipt
        old_receipt.ready = False
        self.c.start()
        self.c.tick()
        self.c.configure(dict(program="read", brightness=37))
        self.client.receipt = Receipt()
        self.advance(1)
        snapshot = self.c.status()["now"]["sent"]
        self.assertEqual(snapshot, sent_pair(up={"ct": 250}, down={"ct": 250}, program="read",
                                        round=48, brightness=37, offset=0))
        old_receipt.ready = True
        self.advance(60)
        self.assertEqual(self.c.status()["now"]["sent"], snapshot)
        self.assertEqual(len(self.client.sent), 4)

    def test_still_settings_change_during_receipt_inspection_sends_new_settings(self):
        self.c.configure(dict(program="dinner", brightness=70, duration=0))
        ready = armed = False

        def inspect():
            nonlocal armed
            self.assertTrue(self.c.lock.acquire(blocking=False), "receipt inspection under lock")
            self.c.lock.release()
            if armed:
                armed = False
                self.c.configure(dict(brightness=20))
            return ready

        self.client.receipt = SimpleNamespace(rc=0, is_published=inspect)
        self.c.start()
        self.c.tick()
        self.assertIsNone(self.c.status()["now"]["sent"])
        self.assertEqual([p["brightness"] for p in self.payloads()], [178, 178])
        self.client.receipt = Receipt()
        ready = armed = True
        self.advance(1)
        self.assertFalse(armed)
        snapshot = sent_pair(up={"ct": 415}, down=f.hs(32, 60), program="dinner",
                        round=48, brightness=20, offset=0)
        self.assertEqual(self.c.status()["settings"]["brightness"], 20)
        self.assertEqual([p["brightness"] for p in self.payloads()], [178, 178, 51, 51])
        self.assertEqual(self.c.status()["now"]["sent"], snapshot)
        self.advance(60)
        self.assertEqual(len(self.client.sent), 4)
        self.assertEqual(self.c.status()["now"]["sent"], snapshot)
        self.assertIsNone(self.c._wait_timeout())

    def test_swing_ct_multiple_stops_and_ring_unwrapped_hues(self):
        scene = dict(f.PROGRAM_BY_ID["sea"], id="fixture", colours=[{"ct":153,"position":0},{"ct":300,"position":.5},{"ct":500,"position":1}])
        with mock.patch.dict(f.PROGRAM_BY_ID, fixture=scene):
            self.assertTrue(f.valid_programs([scene]))
            for phase, expected in ((0,153),(.125,226),(.25,300),(.375,400),(.5,500),(.75,300),(1,153)):
                self.assertEqual(f.colour("fixture",phase),{"ct":expected})
            payload = f.step_payloads(play_settings(program="fixture",round=24,offset=180),0)
            self.assertEqual(payload["up"]["color_temp"],178)
            self.assertEqual(payload["down"]["color_temp"],467)
            scene.update(plays="loop", colours=[dict(f.hs(350,50),position=0),dict(f.hs(710,100),position=.5)])
            self.assertEqual(f.colour("fixture",.25),f.hs(350,75))
            scene.update(transition=0,colours=[dict(f.hs(720,45),position=0),{"ct":200,"position":.5}])
            self.assertEqual(f.colour("fixture",0),f.hs(0,45))

    def test_steps_offsets_for_three_four_and_eight_stops(self):
        for pid, lower in (("nikolaus", (f.hs(0, 95), f.hs(0, 95), f.hs(42, 80))),
                           ("krampus", (f.hs(0), f.hs(18), f.hs(345))),
                           ("carnival", (f.hs(0), f.hs(55), f.hs(175)))):
            for offset, want in zip((0, 90, 180), lower):
                payload = f.step_payloads(play_settings(program=pid, offset=offset), 0)["down"]
                self.assertEqual(f.hs(payload["color"]["hue"], payload["color"]["saturation"]), want)
        self.c.configure(dict(program="carnival", round=8, offset=90))
        self.play()
        self.assertEqual(self.c.next_step, 1)
        self.advance(3.1)
        self.assertEqual([p["color"]["hue"] for p in self.payloads()], [120, 210])
        self.assertAlmostEqual(self.c.next_step, 4)
        self.advance(1)  # Delayed handoffs still keep the one-second floor.
        self.assertEqual([p["color"]["hue"] for p in self.payloads()[-2:]], [175, 270])

    def test_idle_never_starts_and_phase_is_kept(self):
        self.assertFalse(self.c.status()["running"])
        self.assertEqual(self.c.status()["now"]["phase"], 0)
        self.command({"state": "ON"})
        self.advance(100)
        self.assertEqual(self.client.sent, [])
        self.play()
        self.advance(12)
        self.c.stop("warm")
        phase = self.c.status()["now"]["phase"]
        self.advance(100)
        self.assertEqual(self.c.status()["now"]["phase"], phase)

    def test_intervals_and_brightness_boundaries(self):
        for program in ("rainbow", "sunset", "sea", "party"):
            for seconds, expected in ((8, 1), (48, 2), (300, 4)):
                settings = play_settings(program=program, round=seconds)
                self.assertAlmostEqual(f.interval(settings), max(1, seconds * .1666) if program == "party" else expected)
        for percent, expected in ((5, 13), (80, 203), (100, 254)):
            self.assertEqual(f.step_payloads(play_settings(brightness=percent), 0)["up"]["brightness"], expected)

    def test_colour_functions_at_fixed_phases(self):
        vectors = {
            "rainbow": [0, 90, 180, 270],
            "sunset": [330, 7.5, 45, 7.5],
            "sea": [160, 212.5, 265, 212.5],
            "party": [0, 35, 190, 280],
        }
        for program, expected in vectors.items():
            for phase, hue in zip((0, .25, .5, .75), expected):
                with self.subTest(program=program, phase=phase):
                    self.assertAlmostEqual(f.colour(program, phase)["hue"], hue)
            self.assertEqual(f.colour(program, 1)["hue"], expected[0])
        for index, hue in enumerate((0, 35, 120, 190, 280, 320)):
            self.assertEqual(f.colour("party", (index + .5) / 6)["hue"], hue)

    def test_both_lamps_all_offsets_and_fade_target(self):
        rows = json.loads((ROOT / "tests/fixtures/payloads-v2.json").read_text())["cases"]
        for row in rows:
            if row["section"] != "both-lamps-all-offsets":
                continue
            payloads = f.step_payloads(row["settings"], row["phase"])
            self.assertEqual(payloads,row["new"])
            for payload in payloads.values():
                self.assertTrue(0<=payload["color"]["hue"]<360)
                self.assertEqual(payload["color"]["saturation"],100)

    def test_step_schedule_and_rapid_changes_have_one_second_floor(self):
        with mock.patch.object(self.c, "_save"):
            self.c.start()
            self.c.tick()
            for i in range(500):
                self.clock.advance(.01)
                self.c.configure(dict(brightness=5 + i % 96))
                self.c.tick()
        times = [entry[0] for entry in self.client.sent[::2]]
        self.assertGreaterEqual(len(times), 4)
        self.assertTrue(all(b - a >= 1 for a, b in zip(times, times[1:])))
        self.assertTrue(all(sum(a <= t < a + 1 for t, _, _ in self.client.sent) <= 2 for a in times))

    def test_regular_steps_wait_for_interval(self):
        self.c.start()
        self.c.tick()
        self.advance(1.999)
        self.assertEqual(len(self.client.sent), 2)
        self.advance(.002)
        self.assertEqual(len(self.client.sent), 4)

    def test_round_change_preserves_phase(self):
        self.play()
        self.clock.advance(12)
        self.c.configure(dict(round=96))
        self.assertAlmostEqual(self.c.status()["now"]["phase"], .25)
        self.clock.advance(24)
        self.assertAlmostEqual(self.c.status()["now"]["phase"], .5)

    def test_start_while_running_keeps_phase_and_restarts_timer(self):
        self.play()
        self.clock.advance(12)
        status = self.c.start()
        self.assertAlmostEqual(status["now"]["phase"], .25)
        self.assertEqual(status["started_at"], self.clock.time())
        self.assertEqual(status["ends_at"], self.clock.time() + 7200)
        self.c.tick()
        self.assertEqual(len(self.client.sent), 2)
        self.c.start()
        self.c.tick()
        self.assertEqual(len(self.client.sent), 2)

    def test_timer_ends_and_repeats_each_look(self):
        for look in ("warm", "off"):
            with self.subTest(look=look):
                self.c.configure(dict(duration=15, end=look))
                self.play()
                self.advance(900)
                self.assertFalse(self.c.status()["running"])
                self.assertEqual(self.c.status()["last_end"]["reason"], "timer")
                self.assertEqual(self.payloads(), [f.LOOKS[look]] * 2)
                self.advance(1)
                self.assertEqual(self.payloads(), [f.LOOKS[look]] * 4)

    def test_duration_zero_and_shortening_into_past(self):
        self.c.configure(dict(duration=0))
        self.play()
        self.advance(10000)
        self.assertTrue(self.c.status()["running"])
        self.assertIsNone(self.c.status()["ends_at"])
        self.client.sent.clear()
        self.c.configure(dict(duration=15, end="off"))
        self.assertFalse(self.c.status()["running"])
        self.assertEqual(self.c.status()["last_end"]["reason"], "timer")
        self.c.tick()
        self.assertEqual(self.payloads(), [f.LOOKS["off"]] * 2)
        self.advance(1)
        self.assertEqual(self.payloads(), [f.LOOKS["off"]] * 4)

    def test_user_stop_both_looks_including_while_idle(self):
        for look in ("warm", "off"):
            self.advance(1)
            self.client.sent.clear()
            self.c.stop(look)
            self.c.tick()
            self.assertEqual(self.payloads(), [f.LOOKS[look]] * 2)
            self.advance(.99)
            self.assertEqual(len(self.client.sent), 2)
            self.advance(.02)
            self.assertEqual(self.payloads(), [f.LOOKS[look]] * 4)
            self.assertEqual(self.c.status()["last_end"]["look"], "default" if look == "warm" else look)

    def test_repeat_cancelled_by_start(self):
        self.play()
        self.c.stop("off")
        self.c.tick()
        self.c.start()
        self.advance(1.1)
        self.assertEqual(sum(payload == f.LOOKS["off"] for payload in self.payloads()), 2)
        self.assertTrue(self.c.status()["running"])

    def test_repeat_cancelled_by_foreign_while_idle(self):
        self.play()
        self.c.stop("warm")
        self.c.tick()
        self.command({"state": "OFF"})
        self.advance(2)
        self.assertEqual(self.payloads(), [f.LOOKS["warm"]] * 2 + [dict(state="OFF")])

    def test_foreign_on_brightness_only_warms_just_that_lamp(self):
        self.play()
        self.command(dict(state="ON", brightness=123))
        self.assertFalse(self.c.status()["running"])
        self.assertEqual(self.c.status()["last_end"]["reason"], "foreign")
        self.assertEqual(self.c.status()["last_end"]["look"], "none")
        self.advance(.69)
        self.assertEqual(self.client.sent, [])
        self.advance(.02)
        self.assertEqual(self.client.sent[0][1], f.TOPICS["up"] + "/set")
        self.assertEqual(self.payloads(), [dict(color_temp=427, transition=2)])
        self.advance(10)
        self.assertEqual(len(self.client.sent), 1)

    def test_foreign_off_json_bare_and_state_subtopic(self):
        for value, suffix in ((dict(state="OFF"), ""), (b"OFF", ""), (b"OFF", "/state")):
            with self.subTest(value=value, suffix=suffix):
                self.play()
                self.command(value, suffix=suffix)
                self.advance(1)
                self.assertFalse(self.c.running)
                self.assertEqual(self.payloads(), [dict(state="OFF")])

    def test_foreign_colour_root_and_subtopics_suppress_warm(self):
        for key in f.COLOUR_KEYS:
            for suffix in ("", "/" + key):
                self.play()
                self.command({key: 1} if not suffix else b"50", suffix=suffix)
                self.advance(1)
                self.assertEqual(self.client.sent, [])

    def test_foreign_last_effective_state_and_colour_accumulate(self):
        self.play()
        self.command(dict(state="OFF"))
        self.command(dict(brightness=40))
        self.command(dict(state="ON", color_temp=350), "down")
        self.command(dict(state="ON"), "down")
        self.advance(1)
        self.assertEqual(self.payloads(), [dict(color_temp=427, transition=2)])
        self.assertEqual(self.client.sent[0][1], f.TOPICS["up"] + "/set")
        self.play()
        self.command(dict(state="OFF"))
        self.command(dict(state="ON"))
        self.advance(1)
        self.assertEqual(len(self.client.sent), 1)

    def test_foreign_brightness_subtopic_and_last_message_debounce(self):
        self.play()
        self.command(b"60", suffix="/brightness")
        self.clock.advance(.6)
        self.command(b"ON", "down", "/state")
        self.advance(.6)
        self.assertEqual(self.client.sent, [])
        self.advance(.11)
        self.assertEqual(self.payloads(), [dict(color_temp=427, transition=2)] * 2)

    def test_foreign_one_off_other_untouched(self):
        self.play()
        self.command(b"OFF", "down")
        self.advance(1)
        self.assertEqual(self.payloads(), [dict(state="OFF")])
        self.assertEqual(self.client.sent[0][1], f.TOPICS["down"] + "/set")

    def test_malformed_and_oversize_foreign_never_raise_or_overwrite(self):
        for payload in (b"{broken", b"x" * 4097, b"\xff", b"[]", b"null"):
            self.play()
            self.command(payload)
            self.advance(1)
            self.assertFalse(self.c.running)
            self.assertEqual(self.client.sent, [])

    def test_retained_commands_ignored_and_availability_parsed(self):
        self.play()
        self.command(b"OFF", retained=True)
        self.assertTrue(self.c.running)
        for lamp, payload, expected in (("up", b'{"state":"online"}', "online"),
                                        ("down", b"offline", "offline")):
            self.c.message(f.TOPICS[lamp] + "/availability", payload, True)
            self.assertEqual(self.c.status()["lamps"][lamp], expected)
        self.c.message(f.TOPICS["up"] + "/availability", b"broken", True)
        self.assertEqual(self.c.status()["lamps"]["up"], "online")

    def test_start_cancels_pending_foreign_followup(self):
        self.play()
        self.command(dict(state="ON"))
        self.c.start()
        self.advance(1)
        self.assertTrue(self.c.running)
        self.assertTrue(all("color" in value for value in self.payloads()))

    def test_inflight_step_invalidated_before_second_lamp(self):
        def foreign():
            self.client.hook = None
            self.command(dict(state="OFF"))
        self.client.hook = foreign
        self.c.start()
        self.c.tick()
        self.assertEqual(len(self.client.sent), 1)
        self.assertFalse(self.c.running)
        self.advance(.5)
        self.assertEqual(len(self.client.sent), 1)

    def test_disconnected_start_and_stop_rejected(self):
        self.c.connection(False)
        for action in (self.c.start, lambda: self.c.stop("warm")):
            with self.assertRaises(ConnectionError):
                action()
        self.assertFalse(self.c.running)

    def test_disconnect_keeps_timer_phase_and_resumes(self):
        self.play()
        self.c.connection(False)
        self.advance(12)
        self.assertEqual(self.client.sent, [])
        self.assertAlmostEqual(self.c.status()["now"]["phase"], .25)
        self.assertTrue(self.c.running)
        self.c.connection(True)
        self.c.tick()
        self.assertEqual(len(self.client.sent), 2)
        self.assertAlmostEqual(self.payloads()[0]["color"]["hue"], 105)

    def test_disconnected_timer_reconnect_grace_and_no_repeat(self):
        for lateness, count in ((0, 2), (599, 2), (600, 2), (601, 0)):
            with self.subTest(lateness=lateness):
                self.c.configure(dict(duration=15))
                self.play()
                self.c.connection(False)
                self.advance(900 + lateness)
                self.assertFalse(self.c.running)
                self.assertEqual(self.c.last_end["reason"], "timer")
                self.c.connection(True)
                self.c.tick()
                self.advance(2)
                self.assertEqual(len(self.client.sent), count)

    def test_disconnected_timer_followup_cancelled_by_foreign_or_start(self):
        for action in (lambda: self.command(b"OFF"), self.c.start):
            self.c.configure(dict(duration=15))
            self.play()
            self.c.connection(False)
            self.advance(900)
            self.c.connection(True)
            action()
            self.c.tick()
            self.assertTrue(all("color_temp" not in p for p in self.payloads()))

    def test_reconnect_processes_expired_timer_before_becoming_ready(self):
        self.c.configure(dict(duration=15))
        self.play()
        self.c.connection(False)
        self.clock.advance(901)  # No intervening worker tick.
        self.c.connection(True)
        self.c.tick()
        self.advance(2)
        self.assertEqual(self.payloads(), [f.LOOKS["warm"]] * 2)

    def test_failed_reconnect_publish_does_not_consume_timer_look(self):
        self.c.configure(dict(duration=15))
        self.play()
        self.c.connection(False)
        self.advance(900)
        self.client.receipt.rc = 4
        self.c.connection(True)
        self.c.tick()
        self.assertTrue(self.c.connected)
        self.assertIsNotNone(self.c.pending)
        self.client.receipt.rc = 0
        self.client.sent.clear()
        self.c.connection(True)
        self.advance(1)
        self.advance(2)
        self.assertEqual(self.payloads(), [f.LOOKS["warm"]] * 2)

    def test_expired_timer_is_recorded_before_new_start(self):
        self.c.configure(dict(duration=15))
        self.play()
        self.clock.advance(901)
        status = self.c.start()
        self.assertTrue(status["running"])
        self.assertEqual(status["last_end"]["reason"], "timer")
        self.c.tick()
        self.assertTrue(all("color_temp" not in p for p in self.payloads()))

    def test_slow_paho_does_not_accumulate_messages(self):
        self.c.start()
        self.c.tick()
        self.client.receipt.ready = False
        for _ in range(100):
            self.advance(4)
        self.assertEqual(len(self.client.sent), 2)
        self.client.receipt.ready = True
        self.c.tick()
        self.assertEqual(len(self.client.sent), 4)

    def test_shutdown_once_persisted_and_worker_wait_is_bounded(self):
        self.play()
        self.c.configure(dict(end="off"))
        self.c.shutdown()
        self.c.shutdown()
        self.c._work()
        self.assertEqual(self.payloads(), [f.LOOKS["off"]] * 2)
        self.advance(2)
        self.assertEqual(len(self.client.sent), 2)
        loaded = f.Controller(self.client, self.root, self.clock)
        self.assertFalse(loaded.running)
        self.assertEqual(loaded.last_end["reason"], "shutdown")

    def test_shutdown_arriving_during_worker_tick_still_publishes_look(self):
        self.c.start()
        tick = self.c.tick
        calls = 0

        def interrupted_tick():
            nonlocal calls
            tick()
            calls += 1
            if calls == 1:
                self.c.shutdown()

        with mock.patch.object(self.c, "tick", side_effect=interrupted_tick):
            self.c._work()
        self.assertEqual(calls, 2)
        self.assertEqual(len(self.client.sent), 4)
        self.assertEqual(self.payloads()[-2:], [f.LOOKS["warm"]] * 2)
        self.assertEqual(self.c.last_end["reason"], "shutdown")

    def test_settings_validate_atomically_and_boundaries(self):
        invalid = [dict(round=True), dict(round=7), dict(round=301), dict(round=8.0),
                   dict(brightness=False), dict(brightness=4), dict(brightness=101),
                   dict(brightness=float("nan")), dict(offset=45), dict(offset=True),
                   dict(duration=1), dict(duration="15"), dict(duration=False),
                   dict(program="bad"), dict(program=[]), dict(end="none"),
                   dict(end=None), dict(unknown=1), dict(round=10, offset=1), [], None]
        for changes in invalid:
            before = self.c.settings.copy()
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.c.configure(changes)
            self.assertEqual(self.c.settings, before)
        for changes in (dict(round=8, brightness=5, offset=90, duration=0, end="off", program="party"),
                        dict(round=300, brightness=100, offset=180, duration=180), {}):
            self.c.configure(changes)

    def test_settings_persist_damaged_defaults_and_symlink_safety(self):
        self.c.configure(dict(round=100, offset=180))
        self.c.tick()
        loaded = f.Controller(self.client, self.root, self.clock)
        self.assertEqual(loaded.settings["round"], 100)
        state = self.root / "settings.json"
        for text in ("{", "[]", '{"settings":{},"last_end":null}',
                     json.dumps(dict(settings=f.DEFAULTS, last_end=dict(at=float("nan"), reason="user", look="off")))):
            state.write_text(text)
            with contextlib.redirect_stderr(io.StringIO()) as logs:
                loaded = f.Controller(self.client, self.root, self.clock)
            self.assertEqual(loaded.settings, f.DEFAULTS)
            self.assertEqual(logs.getvalue(), "farbspiel: saved state invalid; using defaults\n")
        state.unlink()
        target = self.root / "untouched"
        target.write_text("sentinel")
        state.symlink_to(target)
        with contextlib.redirect_stderr(io.StringIO()):
            loaded = f.Controller(self.client, self.root, self.clock)
            loaded.configure(dict(round=99))
            loaded.tick()
        self.assertEqual(target.read_text(), "sentinel")
        self.assertTrue(state.is_symlink())
        self.assertEqual(loaded.settings["round"], 99)

    def test_disk_full_applies_live_and_logs_only_fixed_text(self):
        with mock.patch.object(self.c.store, "_directory", side_effect=OSError("sensitive-exception")):
            with contextlib.redirect_stderr(io.StringIO()) as logs:
                result = self.c.configure(dict(round=99))
                self.c.tick()
        self.assertEqual(result["settings"]["round"], 99)
        self.assertEqual(logs.getvalue(), "farbspiel: state persistence failed\n")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_publish_exception_is_redacted_and_not_under_lock(self):
        with mock.patch.object(self.client, "publish", side_effect=RuntimeError("sensitive-exception")):
            with contextlib.redirect_stderr(io.StringIO()) as logs:
                self.c.start()
                self.c.tick()
        self.assertEqual(logs.getvalue(), "farbspiel: MQTT publish failed\n")
        self.assertTrue(self.c.connected)

    def test_idle_shutdown_preserves_last_end_and_file_without_publishing(self):
        for look in ("warm", "off"):
            self.c.closing = False
            self.c.stop(look)
            self.c.tick()
            self.advance(1)
            before = (self.root / "settings.json").read_bytes()
            last = self.c.last_end.copy()
            self.client.sent.clear()
            self.c.shutdown()
            self.c._work()
            self.assertEqual(self.client.sent, [])
            self.assertEqual(self.c.last_end, last)
            self.assertEqual((self.root / "settings.json").read_bytes(), before)

    def test_pristine_idle_shutdown_does_not_create_state_file(self):
        self.c.shutdown()
        self.c._work()
        self.assertEqual(self.client.sent, [])
        self.assertIsNone(self.c.last_end)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_idle_shutdown_drops_foreign_followup(self):
        self.play()
        self.command(dict(state="ON"))
        last = self.c.last_end.copy()
        self.c.shutdown()
        self.c._work()
        self.advance(1)
        self.assertEqual(self.client.sent, [])
        self.assertEqual(self.c.last_end, last)
        self.assertIsNone(self.c.foreign)

    def test_shutdown_after_unsent_user_off_sends_only_that_look_once(self):
        self.c.stop("off")  # The configured shutdown look is still warm.
        last = self.c.last_end.copy()
        self.clock.advance(.3)
        self.c.shutdown()
        self.c._work()
        self.assertEqual(self.payloads(), [f.LOOKS["off"]] * 2)
        self.assertEqual(self.c.last_end, last)
        self.advance(2)
        self.assertEqual(len(self.client.sent), 2)

    def test_shutdown_after_sent_user_off_drops_repeat(self):
        self.c.stop("off")
        self.c.tick()
        last = self.c.last_end.copy()
        self.clock.advance(.3)
        self.c.shutdown()
        self.c._work()
        self.assertEqual(self.payloads(), [f.LOOKS["off"]] * 2)
        self.assertEqual(self.c.last_end, last)

    def test_idle_shutdown_preserves_unsent_timer_look(self):
        self.c.configure(dict(duration=15, end="off"))
        self.play()
        self.clock.advance(900)
        last = self.c.status()["last_end"].copy()
        self.c.shutdown()
        self.c._work()
        self.assertEqual(self.payloads(), [f.LOOKS["off"]] * 2)
        self.assertEqual(self.c.last_end, last)

    def test_disconnect_cancels_user_repeat(self):
        self.c.stop("warm")
        self.c.tick()
        self.clock.advance(.5)
        self.c.connection(False)
        self.clock.advance(60)
        self.c.connection(True)
        self.c.tick()
        self.assertEqual(self.payloads(), [f.LOOKS["warm"]] * 2)
        self.assertIsNone(self.c.pending)

    def test_disconnect_cancels_user_look_before_first_handoff(self):
        self.c.stop("warm")
        self.c.connection(False)
        self.clock.advance(60)
        self.c.connection(True)
        self.c.tick()
        self.assertEqual(self.client.sent, [])
        self.assertIsNone(self.c.pending)

    def test_disconnect_cancels_foreign_followup(self):
        self.play()
        self.command(dict(brightness=80))
        self.clock.advance(.5)
        self.c.connection(False)
        self.clock.advance(60)
        self.c.connection(True)
        self.c.tick()
        self.assertEqual(self.client.sent, [])
        self.assertIsNone(self.c.foreign)

    def test_disconnect_cancels_sent_timer_repeat(self):
        self.c.configure(dict(duration=15))
        self.play()
        self.advance(900)
        self.c.connection(False)
        self.advance(10)
        self.c.connection(True)
        self.c.tick()
        self.assertEqual(self.payloads(), [f.LOOKS["warm"]] * 2)

    def test_disconnect_discards_receipts_from_the_old_connection(self):
        self.play()
        self.client.receipt.ready = False
        self.c.tick()
        self.c.connection(False)
        self.c.connection(True)
        self.client.receipt = Receipt()
        self.advance(1)
        self.assertEqual(len(self.client.sent), 2)
        self.assertTrue(self.c.running)

    def test_reconnect_during_handoff_cannot_leave_a_stale_receipt(self):
        self.client.receipt.ready = False
        def reconnect():
            self.client.hook = None
            self.c.connection(False)
            self.c.connection(True)
        self.client.hook = reconnect
        self.c.start()
        self.c.tick()
        self.assertEqual(self.c.receipts, [])
        self.client.receipt = Receipt()
        self.client.sent.clear()
        self.advance(1)
        self.assertEqual(len(self.client.sent), 2)

    def test_failed_user_look_is_not_retried(self):
        self.c.stop("warm")
        self.client.receipt.rc = 4
        self.c.tick()
        self.assertTrue(self.c.connected)
        self.assertIsNone(self.c.pending)
        self.client.sent.clear()
        self.client.receipt.rc = 0
        self.c.connection(False)
        self.c.connection(True)
        self.advance(60)
        self.assertEqual(self.client.sent, [])

    def test_publish_failure_during_reconnect_cannot_latch_disconnected(self):
        def reconnect():
            self.c.connection(False)
            self.c.connection(True)
            self.client.hook = None
        self.client.hook = reconnect
        self.client.receipt.rc = 4
        self.c.start()
        self.c.tick()
        self.assertTrue(self.c.connected)
        self.client.receipt.rc = 0
        self.client.sent.clear()
        self.advance(1)
        self.assertEqual(len(self.client.sent), 2)

    def test_idle_worker_waits_without_timeout_and_shutdown_wakes_it(self):
        waiting = threading.Event()
        waits = []
        def sleep(timeout):
            waits.append(timeout)
            waiting.set()
            return self.c.wake.wait(timeout)
        self.c.sleep = sleep
        with mock.patch.object(self.c, "tick", wraps=self.c.tick) as tick:
            self.c.start_worker()
            try:
                self.assertTrue(waiting.wait(1))
                self.assertEqual(waits, [None])
                count = tick.call_count
                threading.Event().wait(.12)
                self.assertEqual(tick.call_count, count)
            finally:
                self.c.shutdown()
                self.c.thread.join(timeout=1)
            self.assertFalse(self.c.thread.is_alive())

    def test_worker_deadlines_and_receipt_polling(self):
        self.play()
        self.c.tick()  # Inspect the ready receipts.
        self.assertAlmostEqual(self.c._wait_timeout(), 2)
        self.c.configure(dict(brightness=50))
        self.c.tick()
        self.assertAlmostEqual(self.c._wait_timeout(), 1)
        self.advance(1)
        self.client.receipt.ready = False
        self.c.tick()
        self.assertAlmostEqual(self.c._wait_timeout(), .05)
        self.c.connection(False)
        self.c.tick()
        self.assertAlmostEqual(self.c._wait_timeout(), 7199)
        self.c.configure(dict(duration=0))
        self.c.tick()
        self.assertIsNone(self.c._wait_timeout())

    def test_effective_off_toggle_and_zero_brightness(self):
        for value, suffix in ((dict(state="TOGGLE"), ""), (b"TOGGLE", "/state"),
                              (dict(brightness=0), ""), (dict(state="ON", brightness=0), ""),
                              (b"0", "/brightness")):
            with self.subTest(value=value, suffix=suffix):
                self.play()
                self.command(value, suffix=suffix)
                self.advance(.7)
                self.assertEqual(self.payloads(), [dict(state="OFF")])
                self.advance(.3)

    def test_old_step_does_not_repeat_foreign_off(self):
        self.play()
        self.clock.advance(1)
        self.command(dict(state="OFF"))
        self.advance(.7)
        self.assertEqual(self.client.sent, [])

    def test_recent_step_repeats_off_once_for_each_effective_off_lamp(self):
        self.play()
        self.clock.advance(.99)
        self.command(dict(state="OFF"))
        self.clock.advance(.1)
        self.command(b"OFF", "down", "/state")
        self.advance(.69)
        self.assertEqual(self.client.sent, [])
        self.advance(.02)
        self.assertEqual(self.payloads(), [dict(state="OFF")] * 2)
        self.advance(10)
        self.assertEqual(len(self.client.sent), 2)

    def test_later_on_suppresses_off_correction(self):
        for coloured in (False, True):
            self.play()
            self.command(b"OFF")
            self.clock.advance(.6)
            self.command(dict(state="ON", **(dict(color_temp=300) if coloured else {})))
            self.advance(.7)
            self.assertEqual(self.payloads(), [] if coloured else [dict(color_temp=427, transition=2)])

    def test_step_handed_during_foreign_arrival_is_corrected(self):
        self.play()
        self.clock.advance(2)
        arrived = threading.Event()
        monotonic = self.clock.monotonic
        def clock():
            if threading.current_thread().name == "foreign-arrival":
                arrived.set()
            return monotonic()
        incoming = threading.Thread(target=lambda: self.command(b"OFF"), name="foreign-arrival")
        with mock.patch.object(self.clock, "monotonic", side_effect=clock):
            with self.c.handoff:
                incoming.start()
                self.assertTrue(arrived.wait(1))
                self.clock.advance(.2)
                self.c.tick()  # Handoff after arrival, before message processing.
                self.clock.advance(2)
            incoming.join(timeout=1)
        self.assertFalse(incoming.is_alive())
        self.assertFalse(self.c.running)
        self.client.sent.clear()
        self.c.tick()
        self.assertEqual(self.payloads(), [dict(state="OFF")])

    def test_foreign_before_handoff_invalidates_already_selected_step(self):
        selected, release = threading.Event(), threading.Event()
        real = self.c.handoff
        class Gate:
            def __enter__(gate):
                if threading.current_thread().name == "selected-step":
                    selected.set()
                    if not release.wait(1):
                        raise RuntimeError("test handoff timeout")
                real.acquire()
            def __exit__(gate, *args):
                real.release()
        self.c.handoff = Gate()
        self.c.start()
        worker = threading.Thread(target=self.c.tick, name="selected-step")
        worker.start()
        try:
            self.assertTrue(selected.wait(1))
            self.command(b"OFF")
        finally:
            release.set()
            worker.join(timeout=1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(self.client.sent, [])
        self.advance(.7)
        self.assertEqual(self.client.sent, [])

    def test_fsync_allows_foreign_processing_and_keeps_new_state_dirty(self):
        self.play()
        self.c.configure(dict(brightness=50))
        processed = False
        def fsync(fd):
            nonlocal processed
            if not processed:
                processed = True
                self.assertTrue(self.c.lock.acquire(blocking=False))
                self.c.lock.release()
                self.command(b"OFF")
        with mock.patch.object(f.os, "fsync", side_effect=fsync):
            self.c.tick()
        self.assertFalse(self.c.running)
        self.assertTrue(self.c.dirty)
        self.assertEqual(self.client.sent, [])
        self.advance(.7)
        self.assertEqual(self.payloads(), [dict(state="OFF")])
        loaded = f.Controller(self.client, self.root, self.clock)
        self.assertEqual(loaded.last_end["reason"], "foreign")

    def test_looks_have_floor_and_latest_request_wins(self):
        self.play()
        self.clock.advance(.2)
        self.c.stop("warm")
        self.c.tick()  # A look may immediately follow a colour step.
        self.assertEqual(self.payloads(), [f.LOOKS["warm"]] * 2)
        for look in ("off", "warm", "off"):
            self.clock.advance(.2)
            self.c.stop(look)
            self.c.tick()
            self.assertEqual(len(self.client.sent), 2)
        self.advance(.4)
        self.assertEqual(self.payloads(), [f.LOOKS["warm"]] * 2 + [f.LOOKS["off"]] * 2)
        self.advance(1)
        self.assertEqual(self.payloads()[-2:], [f.LOOKS["off"]] * 2)
        times = [entry[0] for entry in self.client.sent[::2]]
        self.assertTrue(all(b - a >= 1 for a, b in zip(times, times[1:])))

    def test_party_steps_follow_slots_despite_worker_delay(self):
        self.c.configure(dict(program="party", offset=90))
        self.c.start()
        for when, slot in ((0, 0), (8.2, 1), (16.3, 2), (24.1, 3), (40.4, 5), (48.2, 0)):
            self.clock.now = when
            self.c.tick()
            pair = self.payloads()[-2:]
            hues = (0, 35, 120, 190, 280, 320)
            self.assertEqual([p["color"]["hue"] for p in pair], [hues[slot], hues[(slot + 1) % 6]])
            events = [0,.0833,.1667,.25,.3333,.4167,.5,.5833,.6667,.75,.8333,.9167,1]
            next_event = next(p for p in events if p > (when % 48)/48)
            self.assertAlmostEqual(self.c.next_step, math.floor(when/48)*48 + next_event*48)

    def test_party_settings_wait_for_near_boundary(self):
        self.c.configure(dict(program="party", round=12))
        self.play()
        self.clock.advance(1.7)
        self.c.configure(dict(offset=180))
        self.c.tick()
        self.assertEqual(self.client.sent, [])
        self.advance(.3004)  # Rounded first stop .1667 * 12; settings ride the event.
        self.assertEqual(len(self.client.sent), 2)
        self.advance(.71)
        self.assertEqual(len(self.client.sent), 2)
        self.assertEqual([p["color"]["hue"] for p in self.payloads()[-2:]], [35, 280])
        self.assertAlmostEqual(self.c.next_step, 3.9996)

    def test_party_exact_boundaries_do_not_repeat_slots_from_roundoff(self):
        for period in (8, 12, 48, 300):
            self.c.configure(dict(program="party", round=period, duration=0))
            self.c.start()
            start = self.clock.now
            for index in range(120):
                self.clock.now = start + (index//6 + (0,.1667,.3333,.5,.6667,.8333)[index%6])*period
                self.c.tick()
                expected = (0, 35, 120, 190, 280, 320)[index % 6]
                self.assertEqual(self.payloads()[-2]["color"]["hue"], expected, (period, index))
            # Reset the phase with a new controller, rather than pretending a
            # repeated start resets it (the contract preserves the phase).
            self.c = f.Controller(self.client, self.root, self.clock)
            self.client.controller = self.c
            self.c.connection(True)

    def test_shutdown_drains_unready_receipts_with_one_shared_deadline(self):
        waits = []
        clock = self.clock
        class SlowReceipt(Receipt):
            ready = False
            def wait_for_publish(receipt, timeout):
                waits.append(timeout)
                clock.advance(min(.75 if len(waits) == 1 else 10, timeout))
        publish = self.client.publish
        def slow_publish(*args, **kwargs):
            publish(*args, **kwargs)
            return SlowReceipt()
        self.play()
        self.c.shutdown()
        before = self.clock.now
        with mock.patch.object(self.client, "publish", side_effect=slow_publish):
            self.c._work()
        self.assertEqual(self.payloads(), [f.LOOKS["warm"]] * 2)
        self.assertEqual(waits, [2, 1.25])
        self.assertEqual(self.clock.now - before, 2)

    def test_look_handoff_precedes_persistence(self):
        self.c.stop("off")
        def fsync(fd):
            self.assertEqual(self.payloads(), [f.LOOKS["off"]] * 2)
            self.assertTrue(self.c.lock.acquire(blocking=False))
            self.c.lock.release()
        with mock.patch.object(f.os, "fsync", side_effect=fsync) as save:
            self.c.tick()
        self.assertEqual(save.call_count, 2)
        self.assertFalse(self.c.dirty)

    def test_disconnected_tick_still_saves(self):
        self.c.connection(False)
        self.c.configure(dict(round=100))
        self.c.tick()
        loaded = f.Controller(self.client, self.root, self.clock)
        self.assertEqual(loaded.settings["round"], 100)
        self.assertEqual(self.client.sent, [])

    def test_recent_warm_look_repeats_only_off_with_strict_one_second_window(self):
        for delay in (.99, 1.0):
            with self.subTest(delay=delay):
                self.clock.advance(2)
                self.client.sent.clear()
                self.c.stop("warm")
                self.c.tick()
                self.clock.advance(delay)
                self.command(b"OFF")
                self.advance(.7)
                expected = [f.LOOKS["warm"]] * 2 + ([dict(state="OFF")] if delay < 1 else [])
                self.assertEqual(self.payloads(), expected)
                self.advance(2)
                self.assertEqual(self.payloads(), expected)

    def test_warm_repeat_handed_after_foreign_arrival_is_corrected(self):
        self.c.stop("warm")
        self.c.tick()
        self.clock.advance(1)
        arrived = threading.Event()
        monotonic = self.clock.monotonic
        def clock():
            if threading.current_thread().name == "foreign-warm":
                arrived.set()
            return monotonic()
        incoming = threading.Thread(target=lambda: self.command(b"OFF"), name="foreign-warm")
        with mock.patch.object(self.clock, "monotonic", side_effect=clock):
            with self.c.handoff:
                incoming.start()
                self.assertTrue(arrived.wait(1))
                self.clock.advance(.2)
                self.c.tick()
                self.clock.advance(2)
            incoming.join(timeout=1)
        self.assertFalse(incoming.is_alive())
        self.assertEqual(self.payloads(), [f.LOOKS["warm"]] * 4)
        self.c.tick()
        self.assertEqual(self.payloads(), [f.LOOKS["warm"]] * 4 + [dict(state="OFF")])

    def test_idle_warm_race_never_adds_a_warm_followup_and_later_on_cancels_off(self):
        for later in (dict(state="ON"), dict(brightness=40)):
            self.clock.advance(2)
            self.client.sent.clear()
            self.c.stop("warm")
            self.c.tick()
            self.command(b"OFF")
            self.clock.advance(.3)
            self.command(later)
            self.advance(.7)
            self.assertEqual(self.payloads(), [f.LOOKS["warm"]] * 2)

    def test_positive_brightness_subtopic_cancels_off_and_explicit_off_wins(self):
        self.play()
        self.command(b"OFF")
        self.command(b"40", suffix="/brightness")
        self.advance(.7)
        self.assertEqual(self.payloads(), [dict(color_temp=427, transition=2)])
        self.clock.advance(2)
        self.play()
        self.command(dict(state="OFF", brightness=40))
        self.advance(.7)
        self.assertEqual(self.payloads(), [dict(state="OFF")])

    def test_toggles_invert_the_stored_effective_state(self):
        for first, second, suffix in ((b"TOGGLE", b"TOGGLE", "/state"),
                                      ("TOGGLE", "TOGGLE", ""),
                                      (dict(state="TOGGLE"), dict(state="TOGGLE"), ""),
                                      (dict(state="OFF"), dict(state="TOGGLE"), "")):
            with self.subTest(first=first):
                self.clock.advance(2)
                self.play()
                self.command(first, suffix=suffix)
                self.command(second, suffix=suffix)
                self.advance(.7)
                self.assertEqual(self.payloads(), [dict(color_temp=427, transition=2)])

    def test_real_worker_wakes_for_start_settings_and_idle_foreign_debounce(self):
        waits = queue.Queue()
        def sleep(timeout):
            waits.put(timeout)
            # Fake time advances in this test's main thread; only an event
            # releases the worker, making missing wakeups deterministic.
            self.c.wake.wait()
        self.c.sleep = sleep
        self.c.start_worker()
        try:
            self.assertIsNone(waits.get(timeout=1))
            self.c.start()
            self.assertAlmostEqual(waits.get(timeout=1), .05)  # Newly handed receipts.
            self.assertEqual(len(self.client.sent), 2)
            self.clock.advance(1)
            self.c.configure(dict(brightness=50))
            self.assertAlmostEqual(waits.get(timeout=1), .05)
            self.assertEqual(len(self.client.sent), 4)
            self.command(b"OFF")
            self.assertAlmostEqual(waits.get(timeout=1), .7)
            self.clock.advance(.6)
            self.command(dict(brightness=40))
            self.assertAlmostEqual(waits.get(timeout=1), .7)
        finally:
            self.c.shutdown()
            self.c.thread.join(timeout=1)
        self.assertFalse(self.c.thread.is_alive())

    def test_shutdown_waits_for_pending_look_floor(self):
        self.c.stop("warm")
        self.c.tick()
        self.clock.advance(.4)
        self.c.stop("off")
        last = self.c.last_end.copy()
        self.c.shutdown()
        with mock.patch.object(self.c, "sleep", side_effect=self.clock.advance) as sleep:
            self.c._work()
        sleep.assert_called_once_with(.6)
        self.assertEqual([entry[0] for entry in self.client.sent], [0, 0, 1, 1])
        self.assertEqual(self.payloads(), [f.LOOKS["warm"]] * 2 + [f.LOOKS["off"]] * 2)
        self.assertEqual(self.c.last_end, last)

    def test_shutdown_floor_tick_failure_still_saves_and_drains(self):
        self.c.stop("warm")
        self.c.tick()
        self.clock.advance(.4)
        self.c.stop("off")
        self.c.shutdown()
        self.client.receipt.ready = False
        tick = self.c.tick
        def failing_tick():
            tick()
            if self.clock.now == 1:
                self.c.dirty = True
                raise RuntimeError("sensitive-fixture")
        with mock.patch.object(self.c, "sleep", side_effect=self.clock.advance), \
                mock.patch.object(self.c, "tick", side_effect=failing_tick), \
                contextlib.redirect_stderr(io.StringIO()) as logs:
            self.c._work()
        self.assertEqual(logs.getvalue(), "farbspiel: shutdown publish incomplete\n")
        self.assertFalse(self.c.dirty)
        self.assertAlmostEqual(self.client.receipt.waited, 1.4)
        self.assertEqual(self.payloads()[-2:], [f.LOOKS["off"]] * 2)

    def test_commanded_colours_follow_steps_not_settings_and_clear_on_end(self):
        self.assertIsNone(self.c.status()["now"]["sent"])
        self.assertIsNone(self.c.start()["now"]["sent"])
        self.c.tick()
        expected = {lamp: f.hs(payload["color"]["hue"], payload["color"]["saturation"]) for lamp, payload in
                    zip(f.TOPICS, self.payloads()[-2:])}
        expected.update(program="rainbow", round=48, brightness=80, offset=0, transition=100, plays="loop", direction="forward")
        self.assertEqual(self.c.status()["now"]["sent"], expected)
        self.clock.advance(.5)
        changes = dict(program="sea", round=24, brightness=37, offset=180)
        status = self.c.configure(changes)
        self.assertEqual(status["now"]["sent"], expected)
        self.c.tick()
        self.assertEqual(self.c.status()["now"]["sent"], expected)
        self.advance(.5)
        self.assertEqual(status["now"]["sent"], expected)
        expected = {lamp: f.hs(payload["color"]["hue"], payload["color"]["saturation"]) for lamp, payload in
                    zip(f.TOPICS, self.payloads()[-2:])}
        expected.update(changes, transition=100, plays="pingpong", direction="forward")
        self.assertNotEqual(expected["up"], expected["down"])
        status = self.c.status()
        self.assertEqual(status["now"]["sent"], expected)
        for key in ("round", "brightness", "offset"):
            self.assertIs(type(status["now"]["sent"][key]), int)
        for result in (status, self.c.configure({})):
            self.assertIsNot(result["now"]["sent"], self.c.sent)
            result["now"]["sent"].update(up=-1, down=-2, program="party", round=8, brightness=5, offset=90)
            result["settings"].update(program="sunset", round=300, brightness=100, offset=0)
            self.assertEqual(self.c.status()["now"]["sent"], expected)
            self.assertEqual({key: self.c.settings[key] for key in changes}, changes)
        self.assertIsNone(self.c.start()["now"]["sent"])
        self.advance(1)
        self.assertIsNotNone(self.c.status()["now"]["sent"])
        self.assertIsNone(self.c.stop("off")["now"]["sent"])
        self.c.tick()
        self.assertIsNone(self.c.status()["now"]["sent"])

    def test_sent_settings_are_captured_before_computation_lock_is_released(self):
        self.play()
        previous = self.c.status()["now"]["sent"]
        self.clock.advance(2)
        changes = dict(program="sea", round=24, brightness=37, offset=180)
        lock, compute = self.c.lock, f.step_payloads
        computed = False
        observed = []

        def payloads(settings, phase, programs=None):
            nonlocal computed
            self.assertTrue(lock.locked())
            result = compute(settings, phase, programs)
            computed = True
            return result

        def unlock(*args):
            nonlocal computed
            result = lock.__exit__(*args)
            if computed:
                computed = False
                observed.append(self.c.configure(changes)["now"]["sent"])
            return result

        gate = mock.MagicMock(wraps=lock)
        gate.__enter__.side_effect = lock.__enter__
        gate.__exit__.side_effect = unlock
        with mock.patch.object(self.c, "lock", gate), mock.patch.object(f, "step_payloads", side_effect=payloads):
            self.c.tick()
        self.assertEqual(observed, [previous])
        self.assertEqual(self.c.status()["settings"], play_settings(**changes))
        self.assertEqual([p["color"]["hue"] for p in self.payloads()], [30.0, 30.0])
        self.assertEqual([p["brightness"] for p in self.payloads()], [203, 203])
        self.assertEqual(self.c.status()["now"]["sent"],
                         sent_pair(up=f.hs(30.0), down=f.hs(30.0), program="rainbow", round=48, brightness=80, offset=0))
        self.advance(1)
        self.assertEqual({key: self.c.status()["now"]["sent"][key] for key in changes}, changes)

    def test_sent_settings_change_between_handoffs_applies_to_the_next_step(self):
        self.play()
        previous = self.c.status()["now"]["sent"]
        self.clock.advance(2)
        changes = dict(program="party", round=24, brightness=37, offset=180)
        observed = []

        def configure():
            observed.append(self.c.status()["now"]["sent"])
            if len(observed) == 1:
                self.c.configure(changes)

        self.client.hook = configure
        self.c.tick()
        self.client.hook = None
        self.assertEqual(observed, [previous, previous])
        self.assertEqual([p["color"]["hue"] for p in self.payloads()], [30.0, 30.0])
        self.assertEqual([p["brightness"] for p in self.payloads()], [203, 203])
        self.assertEqual(self.c.status()["now"]["sent"],
                         sent_pair(up=f.hs(30.0), down=f.hs(30.0), program="rainbow", round=48, brightness=80, offset=0))
        self.advance(1)
        self.assertEqual(self.c.status()["now"]["sent"], sent_pair(up=f.hs(0), down=f.hs(190), **changes))
        self.assertEqual([p["color"]["hue"] for p in self.payloads()[-2:]], [0, 190])
        self.assertEqual([p["brightness"] for p in self.payloads()[-2:]], [94, 94])

    def test_failed_step_handoffs_preserve_the_previous_sent_snapshot(self):
        for prior in (False, True):
            for fail_at in (1, 2):
                for failure in ("rc", "exception"):
                    with self.subTest(prior=prior, fail_at=fail_at, failure=failure):
                        self.clock.advance(4)
                        self.c.configure(dict(f.DEFAULTS, contract_version=2))
                        self.c.start()
                        if prior:
                            self.c.tick()
                            self.clock.advance(2)
                        previous = self.c.status()["now"]["sent"]
                        self.c.configure(dict(program="sea", round=24, brightness=37, offset=180))
                        publish = self.client.publish
                        calls = 0

                        def failing_publish(*args, **kwargs):
                            nonlocal calls
                            calls += 1
                            receipt = publish(*args, **kwargs)
                            if calls == fail_at:
                                if failure == "exception":
                                    raise RuntimeError("fixture failure")
                                return SimpleNamespace(rc=4)
                            return receipt

                        with mock.patch.object(self.client, "publish", side_effect=failing_publish), \
                                contextlib.redirect_stderr(io.StringIO()):
                            self.c.tick()
                        self.assertEqual(calls, fail_at)
                        self.assertEqual(self.c.status()["now"]["sent"], previous)

    def test_superseded_step_handoffs_cannot_record_a_sent_snapshot(self):
        for supersede in ("start", "stop", "foreign", "reconnect"):
            for at in (1, 2):
                with self.subTest(supersede=supersede, at=at):
                    self.clock.advance(4)
                    self.c.configure(dict(f.DEFAULTS, contract_version=2))
                    self.play()
                    previous = self.c.status()["now"]["sent"]
                    self.clock.advance(2)
                    self.c.configure(dict(program="sea", round=24, brightness=37, offset=180))
                    calls = 0

                    def invalidate():
                        nonlocal calls
                        calls += 1
                        if calls != at:
                            return
                        self.client.hook = None
                        if supersede == "start":
                            self.c.start()
                        elif supersede == "stop":
                            self.c.stop("off")
                        elif supersede == "foreign":
                            self.command(b"OFF")
                        else:
                            self.c.connection(False)
                            self.c.connection(True)

                    self.client.hook = invalidate
                    self.c.tick()
                    self.assertEqual(calls, at)
                    self.assertEqual(self.c.status()["now"]["sent"], previous if supersede == "reconnect" else None)

    def test_sent_snapshot_rechecks_generation_after_both_handoffs(self):
        self.play()
        self.clock.advance(2)
        lock = self.c.lock
        restart = False
        restarted = []

        def publish():
            nonlocal restart
            restart = len(self.client.sent) == 2

        def unlock(*args):
            nonlocal restart
            result = lock.__exit__(*args)
            if restart:
                restart = False
                self.client.hook = None
                restarted.append(self.c.start()["now"]["sent"])
            return result

        gate = mock.MagicMock(wraps=lock)
        gate.__enter__.side_effect = lock.__enter__
        gate.__exit__.side_effect = unlock
        self.client.hook = publish
        with mock.patch.object(self.c, "lock", gate):
            self.c.tick()
        self.assertEqual(restarted, [None])
        self.assertEqual(len(self.client.sent), 2)
        self.assertIsNone(self.c.status()["now"]["sent"])

    def test_commanded_colours_clear_for_timer_foreign_and_shutdown(self):
        for end in (lambda: self.command(b"OFF"), self.c.shutdown,
                    lambda: self.clock.advance(900)):
            self.c.closing = False
            self.clock.advance(2)
            self.c.configure(dict(duration=15))
            self.play()
            self.assertIsNotNone(self.c.status()["now"]["sent"])
            end()
            self.assertIsNone(self.c.status()["now"]["sent"])

    def test_party_settings_can_step_when_next_boundary_has_a_full_second(self):
        self.c.configure(dict(program="party", round=48))
        self.play()
        self.clock.advance(.5)
        self.c.configure(dict(offset=90))
        self.c.tick()
        self.assertEqual(self.client.sent, [])
        self.advance(.5)
        self.assertEqual([p["color"]["hue"] for p in self.payloads()], [0, 35])
        self.assertAlmostEqual(self.c.next_step, 3.9984)
        self.advance(7.0016)
        self.assertEqual([p["color"]["hue"] for p in self.payloads()[-2:]], [35, 120])

    def test_party_round_eight_boundaries_survive_rapid_settings_changes(self):
        self.c.configure(dict(program="party", round=8, duration=0))
        self.c.start()
        self.c.tick()
        hues = (0, 35, 120, 190, 280, 320)
        with mock.patch.object(self.c, "_save"):
            for slot in range(1, 25):
                positions = (0,.1667,.3333,.5,.6667,.8333)
                previous = ((slot-1)//6 + positions[(slot-1)%6])*8
                boundary = (slot//6 + positions[slot%6])*8
                for fraction in range(1, 100):
                    self.clock.now = previous + (boundary - previous) * fraction / 100
                    self.c.configure(dict(brightness=5 + fraction % 96, offset=180))
                    self.c.tick()
                self.assertEqual(len(self.client.sent), slot * 2)
                self.clock.now = boundary
                self.c.tick()
                self.assertEqual(len(self.client.sent), (slot + 1) * 2)
                self.assertEqual([p["color"]["hue"] for p in self.payloads()[-2:]],
                                 [hues[slot % 6], hues[(slot + 3) % 6]])
                self.assertEqual(self.client.sent[-1][0], boundary)
                self.assertEqual(self.c.status()["now"]["sent"],
                                 sent_pair(up=f.hs(hues[slot % 6]), down=f.hs(hues[(slot + 3) % 6]),
                                      program="party", round=8, brightness=5 + 99 % 96, offset=180))


class V2ContractTests(unittest.TestCase):
    setUp = ControllerTests.setUp
    advance = ControllerTests.advance
    play = ControllerTests.play
    payloads = ControllerTests.payloads

    def scene(self, colours, **values):
        value = dict(f.PROGRAM_BY_ID["rainbow"], id="fixture", colours=colours)
        value.update(values)
        return mock.patch.dict(f.PROGRAM_BY_ID, fixture=value)

    def test_all_31_baseline_recipes_and_ideal_paths(self):
        old = json.loads((ROOT / "tests/fixtures/payloads-v1_1.json").read_text())["programs"]
        self.assertEqual(len(old),31)
        self.assertEqual([p["id"] for p in old],[p["id"] for p in f.PROGRAMS])
        for before in old:
            after = f.PROGRAM_BY_ID[before["id"]]
            for key in ("id","names","group","tempo","bri","season"):
                self.assertEqual(before[key],after[key])
            kind = before["kind"]
            self.assertEqual(after["transition"],0 if kind in ("steps","still") else 100)
            self.assertEqual(after["plays"],"pingpong" if kind=="swing" else "loop")
            self.assertEqual(after["direction"],"forward")
            self.assertFalse(after["edited"])
            self.assertEqual(after["targets"],{"pendant":{"source":"self"}})
            if kind=="ring":
                self.assertEqual(after["colours"],[dict(f.hs(h),position=i/4) for i,h in enumerate((0,90,180,270))])
            else:
                self.assertEqual([{k:v for k,v in c.items() if k!="position"} for c in after["colours"]],before["colours"])
                if kind!="still":
                    n=len(before["colours"])
                    self.assertEqual([c["position"] for c in after["colours"]],[round(k/(n-1 if kind=="swing" else n),4) for k in range(n)])
            for u in (.023,.127,.263,.417,.541,.731,.913):
                stops=before["colours"]
                if kind=="ring":
                    want=f.hs(round(u*360,1))
                elif kind=="swing":
                    x=(1-abs(2*u-1))*(len(stops)-1)
                    k=min(math.floor(x),len(stops)-2)
                    a,b=stops[k:k+2]
                    want=f.hs(round((a["hue"]+(b["hue"]-a["hue"])*(x-k))%360,1),a["sat"]+(b["sat"]-a["sat"])*(x-k))
                else:
                    want=stops[0 if kind=="still" else math.floor(u*len(stops))]
                got=f.colour(before["id"],u)
                self.assertEqual(got.keys(),want.keys())
                for key in got:
                    self.assertAlmostEqual(got[key],want[key],places=7)

    def test_v2_settings_discriminator_ranges_selection_and_atomicity(self):
        self.c.configure(dict(contract_version=2,round=2,brightness=1,offset=359,duration=1440,
                              transition=25,plays="pingpong",direction="reverse",end="warm",light="pendant"))
        self.assertEqual(self.c.settings["end"],"default")
        self.c.configure({"contract_version":2})
        # Legacy subsets retain untouched wider values and use the same engine.
        self.c.configure({"brightness":5})
        self.assertEqual(self.c.settings["offset"],359)
        self.c.configure({"program":"party"})
        self.assertEqual([self.c.settings[k] for k in ("transition","plays","direction")],[0,"loop","forward"])
        self.assertEqual((self.c.settings["round"],self.c.settings["brightness"]),(2,5))
        self.c.configure(dict(contract_version=2,program="sea",transition=25,plays="loop",direction="reverse"))
        self.assertEqual([self.c.settings[k] for k in ("transition","plays","direction")],[25,"loop","reverse"])
        invalid=[{"contract_version":v} for v in (None,True,False,1,3,2.0,"2",[],{})]
        invalid += [{k:v} for k,v in (("light","pendant"),("transition",0),("plays","loop"),("direction","forward"),("engine","v2"))]
        invalid += [dict(contract_version=2,**{k:v}) for k,values in {
            "round":(1,3601,2.0,True),"brightness":(0,101,False),"offset":(-1,360,.5),
            "duration":(-1,1441,True),"transition":(-1,101,25.0,True),"light":("other",None),
            "plays":("steps",None),"direction":("backward",None),"end":("none",None),"engine":("v2",)
        }.items() for v in values]
        for changes in invalid:
            before=self.c.settings.copy()
            with self.subTest(changes=changes),self.assertRaises(ValueError):
                self.c.configure(changes)
            self.assertEqual(before,self.c.settings)
        for fields in (dict(round=3600,brightness=100,offset=0,duration=0,transition=100),
                       dict(round=2,brightness=1,offset=359,duration=1,transition=0)):
            self.c.configure(dict(contract_version=2,**fields))

    def test_same_v1_v2_and_imported_settings_use_identical_execution(self):
        legacy=dict(program="party",round=48,brightness=80,offset=90,duration=15,end="warm")
        with tempfile.TemporaryDirectory() as a,tempfile.TemporaryDirectory() as b:
            (Path(b)/"settings.json").write_text(json.dumps(dict(settings=legacy,last_end=None)))
            explicit=f.Controller(self.client,a,self.clock)
            imported=f.Controller(self.client,b,self.clock)
            self.c.configure(legacy)
            explicit.configure(dict(legacy,contract_version=2))
            self.assertEqual(self.c.settings,explicit.settings)
            self.assertEqual(self.c.settings,imported.settings)
            for u in (0,1/12,.25,.99):
                payload=f.step_payloads(self.c.settings,u)
                self.assertEqual(payload,f.step_payloads(explicit.settings,u))
                self.assertEqual(payload,f.step_payloads(imported.settings,u))
            self.assertFalse(imported.running)
            self.assertFalse(imported.dirty)
            self.assertFalse((Path(b)/"settings-v1.json").exists())

    def test_catalogue_positions_numbers_names_ownership_and_still_defaults(self):
        base=deepcopy(f.PROGRAM_BY_ID["rainbow"])
        for positions in ((0,0),(.5,.2),(0,1),(0,.12345),(0,True)):
            p=dict(base,colours=[dict(f.hs(h),position=x) for h,x in zip((0,120),positions)])
            self.assertFalse(f.valid_programs([p]))
        p=dict(base,colours=[dict(f.hs(0),position=0),dict(f.hs(120),position=1)],plays="pingpong")
        self.assertTrue(f.valid_programs([p]))
        for name in (" ","\u00a0\u2003","a\ud800","a\u0085","a\u061c","a\u2028","a\u2069"):
            self.assertFalse(f.valid_programs([dict(base,names={"en":name,"de":name})]))
        self.assertTrue(f.valid_name("💡"*32))
        for number in (.12345,1e-5,True,float("nan"),float("inf")):
            self.assertFalse(f.valid_colour({"hue":number,"sat":100}))
        mine=dict(base,id="mine-0123456789abcdef",group="mine",names={"en":"Example","de":"Example"})
        self.assertTrue(f.valid_programs([mine]))
        self.assertFalse(f.valid_programs([dict(mine,group="colour")]))
        self.assertFalse(f.valid_programs([dict(mine,id="fixture")]))
        self.assertFalse(f.valid_programs([dict(mine,edited=True)]))
        still=f.PROGRAM_BY_ID["dinner"]
        for change in (dict(tempo=8),dict(transition=1),dict(plays="pingpong"),dict(direction="reverse")):
            self.assertFalse(f.valid_programs([dict(still,**change)]))

    def test_shortest_hue_tie_mired_and_mixed_profile_vectors(self):
        for a,b,w,want in ((f.hs(350),f.hs(10),.5,f.hs(0)),(f.hs(0),f.hs(180),.5,f.hs(90)),
                           ({"ct":200},{"ct":400},.5,{"ct":300}),({"ct":200},{"ct":201},.5,{"ct":200})):
            self.assertEqual(f.normal_colour(f.interpolate(a,b,w)),want)
        for a,b,want in ((f.hs(30,70),{"ct":370},f.hs(30.1,67.465923)),
                         (f.hs(240),{"ct":200},f.hs(249.6,40.981219))):
            self.assertEqual(f.normal_colour(f.interpolate(a,b,.5)),want)
            self.assertEqual(f.interpolate(a,b,0),a)
            self.assertEqual(f.interpolate(a,b,1),b)

    def test_decimal_hue_ties_normalize_endpoints_and_turn_positive(self):
        for start,end in itertools.product((50.4,410.4),(230.4,590.4)):
            for weight,want in ((.25,95.4),(.5,140.4),(.75,185.4)):
                self.assertEqual(f.normal_colour(f.interpolate(f.hs(start),f.hs(end),weight)),f.hs(want))
        # Integer ten-thousandths give an independent exact reference for ties.
        for ticks in range(0,3600000,7919):
            start=ticks/10000+360
            end=((ticks+1800000)%3600000)/10000
            want=((ticks+900000)%3600000)/10000
            self.assertAlmostEqual(f.interpolate(f.hs(start),f.hs(end),.5)["hue"],want,places=9)
        for end,want in ((230.3999,140.39995),(230.4001,320.40005)):
            self.assertAlmostEqual(f.interpolate(f.hs(410.4),f.hs(end),.5)["hue"],want,places=9)
        with self.scene([dict(f.hs(410.4),position=0),dict(f.hs(230.4),position=.5)]):
            self.assertEqual(f.colour("fixture",.25,play_settings(program="fixture")),f.hs(140.4))

    def test_near_endpoint_weights_preserve_ct_source_forms(self):
        ct,hue={"ct":370},f.hs(0,95)
        for a,b in ((ct,hue),(hue,ct),(ct,{"ct":200})):
            for weight in (0,1e-16,1e-9):
                self.assertEqual(f.interpolate(dict(a,position=.2),b,weight),a)
            for weight in (1,1-1e-16,1-1e-9):
                self.assertEqual(f.interpolate(a,dict(b,position=.7),weight),b)
        self.assertIn("hue",f.interpolate(ct,hue,2e-9))
        self.assertIn("hue",f.interpolate(hue,ct,1-2e-9))

    def test_ct_hold_end_reverse_and_pingpong_send_exact_temperature(self):
        reverse=play_settings(program="nikolaus",round=24,transition=25,direction="reverse")
        payload=f.step_payloads(reverse,1/24)["up"]
        self.assertEqual(payload["color_temp"],370)
        self.assertNotIn("color",payload)
        self.assertAlmostEqual(payload["transition"],.9998)
        hold=f.step_payloads(dict(reverse,round=60),4.9995/60)["up"]
        self.assertEqual(hold["color_temp"],370)
        self.assertEqual(hold["transition"],.3)
        pingpong=play_settings(program="austria",round=2,transition=25,plays="pingpong",offset=45)
        payload=f.step_payloads(pingpong,10833/20000)["down"]
        self.assertEqual(payload["color_temp"],200)
        self.assertNotIn("color",payload)
        pingpong=play_settings(program="nikolaus",round=24,transition=1,plays="pingpong",offset=240)
        payload=f.step_payloads(pingpong,16/24)["down"]
        self.assertEqual(payload.get("color_temp"),370)
        self.assertNotIn("color",payload)
        self.assertAlmostEqual(payload["transition"],.0004)
        self.c.configure(dict(reverse,contract_version=2))
        self.c.start()
        self.clock.now=1
        self.c.tick()
        self.assertEqual(self.payloads()[0]["color_temp"],370)
        self.assertEqual(self.c.status()["now"]["sent"]["up"],{"ct":370})

    def test_ct_scheduler_sweep_never_sends_endpoint_hs_approximations(self):
        # Fixed xy-srgb-d65-v1 endpoint vectors, independently calculated.
        approximations=((299.0,2.428414),(28.4,18.511995),(30.3,65.002996))
        programs=tuple(p["id"] for p in f.PROGRAMS if any("ct" in c for c in p["colours"]))
        hits=[]
        total=0
        for pid,soft,plays,direction,offset,period in itertools.product(
                programs,(1,2,5,10,25,50,100),("loop","pingpong"),
                ("forward","reverse"),(0,45,90,180,240,359),(24,60)):
            clock=Clock()
            client=Client(clock)
            c=f.Controller(client,self.root,clock)
            c._save=lambda:None
            c.connection(True)
            c.configure(dict(contract_version=2,program=pid,transition=soft,plays=plays,
                             direction=direction,offset=offset,round=period,duration=0))
            c.start()
            while clock.now<2*period:
                c.tick()
                c.dirty=False
                wait=c._wait_timeout()
                if f.PROGRAM_BY_ID[pid]["kind"]=="still":
                    self.assertIsNone(wait)
                    self.assertEqual(len(client.sent),2)
                    for (_,_,payload),stop in zip(client.sent,f.PROGRAM_BY_ID[pid]["colours"]):
                        if "ct" in stop:
                            self.assertEqual(payload.get("color_temp"),stop["ct"])
                            self.assertNotIn("color",payload)
                    break
                self.assertIsNotNone(wait)
                clock.now+=max(wait,1e-6)
            for _,_,payload in client.sent:
                total+=1
                colour=payload.get("color")
                if colour and any(abs((colour["hue"]-h+180)%360-180)<=.1
                                  and abs(colour["saturation"]-s)<2e-6 for h,s in approximations):
                    hits.append((pid,soft,plays,direction,offset,period,payload))
        self.assertGreater(total,100000)
        self.assertEqual(hits,[])

    def test_uneven_holds_loop_wrap_and_pingpong_endpoints(self):
        with self.scene([dict(f.hs(0),position=0),dict(f.hs(120),position=.5)]):
            for soft,x,want in ((0,.499,0),(0,.5,120),(25,.375,0),(25,.4375,60),(25,.5,120),(100,.25,60)):
                settings=play_settings(program="fixture",transition=soft)
                self.assertEqual(f.colour("fixture",x,settings),f.hs(want))
        with self.scene([dict(f.hs(0),position=.1),dict(f.hs(120),position=.7)]):
            settings=play_settings(program="fixture")
            self.assertEqual(f.colour("fixture",.9,settings),f.hs(60))
            self.assertEqual(f.colour("fixture",0,settings),f.hs(30))
            settings.update(plays="pingpong")
            for u,want in ((0,0),(.025,0),(.4,120),(.5,120),(.6,120),(.975,0)):
                self.assertEqual(f.colour("fixture",u,settings),f.hs(want))
        with self.scene([dict(f.hs(0),position=0),dict(f.hs(120),position=1)],plays="pingpong"):
            settings=play_settings(program="fixture",transition=0)
            self.assertEqual(f.colour("fixture",.5,settings),f.hs(120))
            self.assertEqual(f.colour("fixture",.5001,settings),f.hs(0))
            # A play override accepts the hard 0/1 seam without moving stops.
            settings.update(plays="loop",transition=100,round=24)
            payload=f.step_payloads(settings,.99)["up"]
            self.assertEqual(payload["color"]["hue"],120)
            self.assertAlmostEqual(payload["transition"],.24)

    def test_both_pingpong_legs_reverse_and_offsets_before_folding(self):
        with self.scene([dict(f.hs(0),position=0),dict(f.hs(120),position=1)],plays="pingpong"):
            for reverse,offset,u in itertools.product((False,True),(0,45,90,180,359),(.1,.3,.6,.9)):
                settings=play_settings(program="fixture",direction="reverse" if reverse else "forward",offset=offset)
                for shift in (0,offset/360):
                    q=(u+shift)%1
                    if reverse:q=(-q)%1
                    want=round((1-abs(2*q-1))*120,1)
                    self.assertEqual(f.colour("fixture",u+shift,settings),f.hs(want))
        with self.scene([dict(f.hs(0),position=0),dict(f.hs(120),position=.5)]):
            for soft in (0,25,100):
                forward=play_settings(program="fixture",transition=soft)
                reverse=dict(forward,direction="reverse")
                for u in (.1,.3,.4,.7,.9):
                    self.assertEqual(f.colour("fixture",u,reverse),f.colour("fixture",(-u)%1,forward))

    def test_segment_aware_shared_horizon_and_no_early_hold_blend(self):
        with self.scene([dict(f.hs(0),position=0),dict(f.hs(120),position=.5)]):
            settings=play_settings(program="fixture",round=8,transition=25,offset=90)
            a=f.step_payloads(settings,0)
            self.assertEqual([p["transition"] for p in a.values()],[.3,.3])
            self.assertEqual([p["color"]["hue"] for p in a.values()],[0,0])
            b=f.step_payloads(settings,.125)
            self.assertEqual(b["up"]["transition"],.3)
            self.assertEqual(b["up"]["color"]["hue"],0)
            self.assertEqual(b["down"]["transition"],1)
            self.assertEqual(b["down"]["color"]["hue"],120)
            # Reverse at a hold end enters a hold, rather than a new blend.
            reverse=dict(settings,direction="reverse",offset=0)
            self.assertEqual(f.step_payloads(reverse,.625)["up"]["transition"],.3)
        wrap=f.step_payloads(play_settings(round=24),.99)
        self.assertEqual([p["color"]["hue"] for p in wrap.values()],[0,0])
        self.assertAlmostEqual(wrap["up"]["transition"],.24)
        party=f.step_payloads(play_settings(program="party",round=24,offset=90),1/12)
        self.assertEqual([p["color"]["hue"] for p in party.values()],[0,120])
        self.assertEqual([p["transition"] for p in party.values()],[.3,.3])

    def test_short_segments_floor_and_shifted_lower_events(self):
        self.c.configure(dict(contract_version=2,program="party",round=48,offset=90,duration=0))
        self.play()
        self.assertAlmostEqual(self.c.next_step,3.9984)
        self.advance(3.9984)
        self.assertEqual([p["color"]["hue"] for p in self.payloads()],[0,120])
        self.c.configure(dict(contract_version=2,round=2,offset=359,transition=100,direction="reverse"))
        self.client.sent.clear()
        for _ in range(50):
            self.advance(.1)
            self.c.configure(dict(contract_version=2,brightness=1))
        times=[r[0] for r in self.client.sent[::2]]
        self.assertGreaterEqual(len(times),3)
        self.assertTrue(all(b-a>=1-1e-9 for a,b in zip(times,times[1:])))

    def test_still_ignores_all_unused_controls_and_keeps_captured_settings(self):
        self.c.configure({"program":"dinner"})
        self.play()
        sent=self.c.status()["now"]["sent"]
        self.advance(1)
        self.c.configure(dict(contract_version=2,round=2,offset=359,transition=25,plays="pingpong",direction="reverse"))
        self.c.tick()
        self.assertEqual(self.client.sent,[])
        self.assertEqual(self.c.status()["now"]["sent"],sent)
        self.assertEqual(sent["transition"],0)
        self.c.configure(dict(contract_version=2,brightness=1))
        self.c.tick()
        self.assertEqual(len(self.client.sent),2)

    def test_status_exact_aliases_phase_device_refs_and_serialized_size_bound(self):
        expected={"contract_version","library_revision","library_pending","running","started_at","ends_at","server_time",
                  "last_end","settings","now","lamps","mqtt","programs","hidden_programs","favourites","chosen","lights"}
        self.c.start()
        self.clock.advance(12)
        status=self.c.status()
        self.assertEqual(set(status),expected)
        self.assertEqual(status["contract_version"],2)
        self.assertEqual(status["library_revision"],0)
        self.assertFalse(status["library_pending"])
        self.assertEqual(status["now"]["phase"],.25)
        self.assertEqual(len(status["settings"]),10)
        light=status["lights"][0]
        self.assertEqual(set(light),{"id","name","kind","state","devices","playback"})
        self.assertEqual(light["state"],"ready")
        self.assertEqual(light["devices"],[{"z2m":"example/light/pendant-up"},{"z2m":"example/light/pendant-down"}])
        for key,value in light["playback"].items():
            self.assertEqual(status[key],value)
        light["playback"]["settings"]["brightness"]=1
        self.assertEqual(status["settings"]["brightness"],80)
        self.assertEqual(status["chosen"],"4")
        self.assertEqual([v["colour"] for v in status["favourites"]],[{"ct":165},{"ct":220},{"ct":270},{"ct":370},{"ct":455},f.hs(30,70)])
        self.assertLessEqual(len(json.dumps(status).encode()),131072)
        with mock.patch.object(self.c.library,"factory",return_value=[dict(f.PROGRAMS[0], names={"en":"ä"*131072,"de":"x"}), *f.PROGRAMS[1:]]):
            with self.assertRaises(f.lib.LibraryError):self.c.status()
        self.c.shutdown()
        self.assertEqual(self.c.status()["lights"][0]["state"],"offline")

    def test_v1_backup_v2_roundtrip_unknown_storage_no_start_or_write_on_load(self):
        legacy=dict(program="sea",round=48,brightness=80,offset=90,duration=15,end="warm")
        last=dict(at=1234,reason="user",look="warm")
        path=self.root/"settings.json"
        original=json.dumps(dict(settings=legacy,last_end=last)).encode()
        path.write_bytes(original)
        c=f.Controller(self.client,self.root,self.clock)
        self.assertFalse(c.running)
        self.assertFalse(c.dirty)
        self.assertEqual(path.read_bytes(),original)
        self.assertEqual(c.last_end,dict(last,look="default"))
        c.configure({"contract_version":2,"brightness":1})
        c.tick()
        self.assertEqual((self.root/"settings-v1.json").read_bytes(),original)
        saved=json.loads(path.read_bytes())
        self.assertEqual(saved["storage_version"],2)
        self.assertNotIn("library_pending",saved)
        d=f.Controller(self.client,self.root,self.clock)
        self.assertEqual(d.settings,c.settings)
        self.assertEqual(d.last_end,c.last_end)
        self.assertFalse(d.running)
        d.configure({"brightness":10});d.tick()
        self.assertEqual((self.root/"settings-v1.json").read_bytes(),original)
        for version in (None,True,1,3,2.0,"2"):
            raw=json.dumps(dict(saved,storage_version=version)).encode();path.write_bytes(raw)
            with contextlib.redirect_stderr(io.StringIO()) as logs:
                d=f.Controller(self.client,self.root,self.clock)
            self.assertEqual(d.settings,f.DEFAULTS)
            self.assertEqual(path.read_bytes(),raw)
            self.assertFalse(d.running)
            self.assertEqual(logs.getvalue(),"farbspiel: saved state invalid; using defaults\n")

    def test_page_product_and_playback_copy(self):
        import re
        source = (ROOT / "service/farbspiel-page.html").read_text()
        class Copy(HTMLParser):
            def __init__(self):
                super().__init__()
                self.excluded = False
                self.text = []
                self.script = False
                self.scripts = []

            def handle_starttag(self, tag, attrs):
                if tag in ("script", "style"):
                    self.excluded = True
                if tag == "script":
                    self.script = True
                self.text.extend(value for key, value in attrs if value is not None
                                 and key in ("aria-label", "aria-description", "title", "alt"))

            def handle_endtag(self, tag):
                if tag in ("script", "style"):
                    self.excluded = False
                if tag == "script":
                    self.script = False

            def handle_data(self, data):
                if not self.excluded:
                    self.text.append(data)
                elif self.script:
                    self.scripts.append(data)

        copy = Copy()
        copy.feed(source)
        self.assertIn("<title>lightycon</title>", source)
        self.assertIn("<h1>lightycon</h1>", source)
        self.assertIn("<span>Abspielen</span>", source)
        self.assertIn('<option value="moving">Farbwechsel</option>', source)
        self.assertIn('<option value="still">Feste Farben</option>', source)
        self.assertIn('say("st1", "Keine Wiedergabe");', source)
        forbidden = r"\b(?:Farbspiel|Still|Lieblingslicht|Lieblingsfarbe|Mired)\b"
        self.assertNotRegex(" ".join(copy.text), forbidden)
        self.assertEqual(len(copy.scripts), 1)
        # Match complete literals, including escaped quotes and template text.
        # Single/double quotes cannot cross lines (e.g. quotes inside regexes).
        literals = re.findall(r'''"(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*'|`(?:\\.|[^`\\])*`''',
                              copy.scripts[0])
        compat = {"X-Farbspiel", "X-Farbspiel-Op", "farbspiel-theme", "farbspiel-preview-paused"}
        for literal in literals:
            value = literal[1:-1]
            if value not in compat:
                self.assertNotRegex(value, forbidden)

    def test_page_exact_v2_decoder_and_ideal_preview_vectors(self):
        import re
        source=(ROOT/"service/farbspiel-page.html").read_text()
        decoder=source[source.index("        function validStatus("):source.index("        async function call(")]
        maths=source[source.index("        function colourAt("):source.index("        // sRGB, 0..1")]
        self.c.configure(dict(contract_version=2,offset=359,transition=25,plays="pingpong",direction="reverse"))
        self.play()
        status=self.c.status()
        checks=r'''
const assert = require("node:assert/strict");
const GROUP={season:1,mood:1,nature:1,colour:1,mine:1};
const REASON={user:1,timer:1,foreign:1,shutdown:1};
const tri=u=>1-Math.abs(2*u-1), frac=x=>((x%1)+1)%1;
'''+maths+decoder+'\nconst base='+json.dumps(status)+r''';
assert.equal(validStatus(base),true);
for (const v of ["2.0","2e0"]) assert.throws(()=>parseStatus(JSON.stringify(base).replace('"contract_version":2','"contract_version":'+v)));
const rawStatus=JSON.stringify(base), catalogueStart=rawStatus.indexOf('"programs":');
assert.throws(()=>parseStatus(rawStatus.slice(0,catalogueStart)+rawStatus.slice(catalogueStart).replace('"sat":100','"sat":100.00000')));
assert.throws(()=>parseStatus(JSON.stringify(base).replace('"contract_version":2','"contract_version":2,"contract_version":2')));
const reject=mutate=>{const s=structuredClone(base);mutate(s);assert.equal(validStatus(s),false);};
for(const v of [null,true,1,3,"2"])reject(s=>s.contract_version=v);
reject(s=>delete s.contract_version);
reject(s=>s.extra=1);
reject(s=>s.settings.engine="v2");
reject(s=>s.settings.offset=360);
reject(s=>s.lights[0].playback.settings.brightness=1);
reject(s=>s.lights[0].room="example");
reject(s=>s.lights[0].devices.push({z2m:"example/third"}));
reject(s=>s.lights[0].devices[1]=s.lights[0].devices[0]);
reject(s=>s.programs[0].targets={pendant:{source:"self"},other:{source:"self"}});
reject(s=>s.programs[0].colours[1].position=s.programs[0].colours[0].position);
reject(s=>s.programs[0].colours[1].position=.12345);
reject(s=>s.programs[0].names.de="\u2066bad");
reject(s=>s.programs[0].names.de="\ud800");
reject(s=>s.now.sent.transition=101);
reject(s=>s.now.sent.plays="steps");
reject(s=>s.now.phase=1);
reject(s=>s.now.interval=3601);
reject(s=>s.hidden_programs.push(s.programs[0]));
const ordered=structuredClone(base);ordered.lights[0].playback=Object.fromEntries(Object.entries(ordered.lights[0].playback).reverse());
assert.equal(validStatus(ordered),true);
const own=structuredClone(base);
own.programs.push({...structuredClone(own.programs.at(-1)),id:"mine-0123456789abcdef",group:"mine",names:{en:"💡",de:"💡"}});
assert.equal(validStatus(own),true);
for(const [a,b,h,s] of [[{hue:30,sat:70},{ct:370},30.1,67.465923],[{hue:240,sat:100},{ct:200},249.6,40.981219]]) {
  const c=blend(a,b,.5);assert.ok(Math.abs(c.hue-h)<=.05);assert.ok(Math.abs(c.sat-s)<=.001);
}
for (const start of [50.4,410.4]) for (const end of [230.4,590.4]) {
  assert.ok(Math.abs(blend({hue:start,sat:100},{hue:end,sat:100},.5).hue-140.4)<1e-9);
}
for (let ticks=0;ticks<3600000;ticks+=7919) {
  const c=blend({hue:ticks/10000+360,sat:100},{hue:((ticks+1800000)%3600000)/10000,sat:100},.5);
  assert.ok(Math.abs(c.hue-((ticks+900000)%3600000)/10000)<1e-9);
}
for (const [end,want] of [[230.3999,140.39995],[230.4001,320.40005]]) {
  assert.ok(Math.abs(blend({hue:410.4,sat:100},{hue:end,sat:100},.5).hue-want)<1e-9);
}
const ct={ct:370}, hs={hue:0,sat:95};
for (const w of [0,1e-16,1e-9]) assert.deepEqual(blend(ct,hs,w),ct);
for (const w of [1,1-1e-16,1-1e-9]) assert.deepEqual(blend(hs,ct,w),ct);
assert.ok("hue" in blend(ct,hs,2e-9));
assert.ok("hue" in blend(hs,ct,1-2e-9));
const decimal={kind:"moving",colours:[{hue:410.4,sat:100,position:0},{hue:230.4,sat:100,position:.5}],transition:100,plays:"loop",direction:"forward"};
assert.ok(Math.abs(colourAt(decimal,.25).hue-140.4)<1e-9);
const nikolaus=base.programs.find(p=>p.id==="nikolaus");
assert.equal(colourAt(nikolaus,4.9995/60,{...nikolaus,transition:25,direction:"reverse"}).ct,370);
const austria=base.programs.find(p=>p.id==="austria");
assert.equal(colourAt(austria,.708325,{...austria,transition:25,plays:"pingpong"}).ct,200);
const p={kind:"moving",colours:[{hue:0,sat:100,position:0},{hue:120,sat:100,position:.5}],transition:25,plays:"loop",direction:"forward"};
assert.equal(colourAt(p,.375).hue,0);assert.ok(Math.abs(colourAt(p,.4375).hue-60)<1e-10);
assert.equal(colourAt(p,.125,{...p,direction:"reverse"}).hue,120);
'''
        result=subprocess.run(["node"],input=checks,text=True,capture_output=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)

    def test_page_v3_notice_stops_controls_polling_and_posts(self):
        # V3 fields other than the version are deliberately opaque to this page.
        replies = (
            '{"contract_version":3}',
            '{"contract_version":3,"lights":[{"name":"<img src=x onerror=alert(1)>"}],'
            '"programs":[{"tempo":1.5,"bri":"untrusted"}],"server_time":null}',
        )
        for raw in replies:
            with self.subTest(raw=raw):
                self.run_page_contract(raw, notice=True)

    def test_page_v2_requests_and_playback_rendering(self):
        fixture = self.page_v2_fixture()
        result = subprocess.run(["node", str(ROOT / "tests/page-contract.cjs"),
                                 str(ROOT / "service/farbspiel-page.html")],
                                input=json.dumps(fixture), text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_page_v2_to_v3_transition_stops_existing_preview(self):
        fixture = dict(raw=json.dumps(self.c.status()), transition='{"contract_version":3}')
        result = subprocess.run(["node", str(ROOT / "tests/page-contract.cjs"),
                                 str(ROOT / "service/farbspiel-page.html")],
                                input=json.dumps(fixture), text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def page_v2_fixture(self):
        fixture = dict(raw=json.dumps(self.c.status()), steps=[])
        for path, body in (("/api/settings", dict(brightness=55)), ("/api/start", {}),
                           ("/api/stop", dict(look="off"))):
            if path == "/api/settings":
                self.c.configure(dict(contract_version=2, **body))
            elif path == "/api/start":
                self.c.start(value=dict(contract_version=2))
            else:
                self.c.stop(dict(contract_version=2, **body))
            self.c.tick()
            status = self.c.status()
            label = (next(p["names"]["de"] for p in status["programs"] if p["id"] == status["settings"]["program"])
                     + " läuft") if status["running"] else "Keine Wiedergabe"
            fixture["steps"].append(dict(path=path, body=body, raw=json.dumps(status), label=label))
        return fixture

    def test_page_unexpected_status_keeps_existing_failure_and_retry(self):
        replies = ("null", "[]", "true", "3", '"3"', '{',
                   '[{"contract_version":3}]', '{"status":{"contract_version":3}}',
                   '{}', '{"contract_version":"3"}', '{"contract_version":4}',
                   '{"contract_version":2}')
        for raw in replies:
            with self.subTest(raw=raw):
                self.run_page_contract(raw, notice=False)
        self.run_page_contract('{"contract_version":3}', notice=False, ok=False)
        self.run_page_contract(json.dumps(dict(contract_version=3, extra="x" * 131072)), notice=False)
        raw = json.dumps(self.c.status())
        # The new version check must not bypass v2 shape or lexical validation.
        for invalid in (raw.replace('"contract_version": 2', '"contract_version": 2.0'),
                        raw.replace('"contract_version": 2', '"contract_version": 2, "contract_version": 2'),
                        json.dumps(dict(self.c.status(), extra=True))):
            self.run_page_contract(invalid, notice=False)

    def run_page_contract(self, raw, *, notice, ok=True):
        result = subprocess.run(["node", str(ROOT / "tests/page-contract.cjs"),
                                 str(ROOT / "service/farbspiel-page.html")],
                                input=json.dumps(dict(raw=raw, notice=notice, ok=ok)),
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_page_library_client_create_conflict_uncertainty_and_single_inflight(self):
        source = (ROOT / "service/farbspiel-page.html").read_text()
        decoder = source[source.index("        function validStatus("):source.index("        async function call(")]
        client = source[source.index("        async function call("):source.index("        function element(")]
        writer = source[source.index("        async function libraryWrite("):source.index("        function readScene(")]
        checks = r'''
const assert = require("node:assert/strict");
const GROUP={season:1,mood:1,nature:1,colour:1,mine:1}, REASON={user:1,timer:1,foreign:1,shutdown:1};
let seq=0,op=0,page="0123456789abcdef",settled=0,seenAt=0,seenWall=0,anchor=0,seenClock=0,fault="",missed=0,again=0,v3=false;
let libraryBusy=false,libraryUncertain=false,libraryNotice="",editorRevision=0,favouriteRevision=0,editorId="rainbow";
const dirty=new Map(),LIMIT_MS=1000,clientId=()=>page,render=()=>{},poll=()=>{},isLive=()=>true;
''' + decoder + client + writer + "\nlet status=" + json.dumps(self.c.status()) + r''';
(async()=>{
const base=structuredClone(status), calls=[];
let release;
global.fetch=(path,options)=>{calls.push({path,body:JSON.parse(options.body),op:options.headers["X-Farbspiel-Op"]});return new Promise(resolve=>release=resolve);};
const first=libraryWrite("/api/chosen",{chosen:"1"},0);
assert.equal(libraryBusy,true);
await libraryWrite("/api/chosen",{chosen:"2"},0);
assert.equal(calls.length,1);
release({ok:true,text:async()=>JSON.stringify({...base,library_revision:1})});
assert.equal(await first,true);assert.equal(libraryBusy,false);assert.equal(editorRevision,1);assert.equal(favouriteRevision,1);
assert.deepEqual(calls[0].body,{chosen:"1",expect:0,contract_version:2});
const own={...base.programs[28],id:"mine-0123456789abcdef",group:"mine",names:{en:"Test",de:"Test"},season:null};
let answer={id:own.id,status:{...base,library_revision:2,programs:[...base.programs,own]}};
global.fetch=async()=>({ok:true,text:async()=>JSON.stringify(answer)});
assert.equal(await libraryWrite("/api/scenes/create",{scene:{}},1),true);
assert.equal(status.library_revision,2);
assert.throws(()=>parseStatus(JSON.stringify(answer).replace('"sat":100','"sat":100.00000')));
global.fetch=async()=>({ok:false,text:async()=>JSON.stringify({error:"stale"})});
assert.equal(await libraryWrite("/api/chosen",{chosen:"2"},0),false);
assert.equal(libraryUncertain,false);assert.match(libraryNotice,/Stand/);
global.fetch=async()=>{calls.push("timeout");throw new Error("aborted");};
assert.equal(await libraryWrite("/api/chosen",{chosen:"2"},2),false);
assert.equal(libraryUncertain,true);
const count=calls.length;await libraryWrite("/api/chosen",{chosen:"2"},2);assert.equal(calls.length,count);
const scene={name:"Test",kind:"moving",colours:[{ct:270,position:0},{ct:370,position:.5}],tempo:48,bri:80,transition:25,plays:"loop",direction:"forward"};
assert.equal(validSceneDraft(scene),true);
for (const positions of [[0,0],[.5,.2],[0,1],[0,.12345]])
 assert.equal(validSceneDraft({...scene,colours:positions.map(position=>({ct:270,position}))}),false);
assert.equal(validSceneDraft({...scene,plays:"pingpong",colours:[{ct:270,position:0},{ct:370,position:1}]}),true);
assert.equal(validSceneDraft({...scene,name:" \u0085"}),false);
assert.equal(validSceneDraft({...scene,name:"💡".repeat(32)}),true);
const still={...scene,kind:"still",colours:[{ct:270},{ct:370}],tempo:null,transition:0,plays:"loop",direction:"forward"};
assert.equal(validSceneDraft(still),true);
for (const index of [0,1]) {
 const draft=structuredClone(still);draft.colours[index].position=0;
 assert.equal(validSceneDraft(draft),false);
}
})().catch(error=>{console.error(error);process.exitCode=1;});
'''
        result = subprocess.run(["node"], input=checks, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_device_configuration_typed_refs_prefer_explicit_ieee(self):
        devices=[{"ieee":"0x0200000000000001"},{"ieee":"0x0200000000000002"}]
        options=f.runtime_options({"FARBSPIEL_DEVICE_UP":json.dumps(devices[0]),"FARBSPIEL_DEVICE_DOWN":json.dumps(devices[1])})
        self.assertEqual(options["devices"],devices)
        c=f.Controller(self.client,self.root,self.clock,devices=devices)
        self.assertEqual(c.status()["lights"][0]["devices"],devices)
        for ref in ({"ieee":"0x020000000000000A"},{"mac":"02:00:00:00:00:0A"},{"z2m":" "},
                    {"z2m":"example/up","ieee":"0x0200000000000001"},{"key":"example"}):
            with self.subTest(ref=ref),self.assertRaises(ValueError):
                f.runtime_options({"FARBSPIEL_DEVICE_UP":json.dumps(ref)})
        for ref in ({"z2m":"example/up"},{"mac":"02:00:00:00:00:01"},devices[0]):
            self.assertTrue(f.valid_device(ref))
        with self.assertRaises(ValueError):
            f.runtime_options({"FARBSPIEL_DEVICE_UP":json.dumps(devices[0]),"FARBSPIEL_DEVICE_DOWN":json.dumps(devices[0])})

    def test_device_ref_derivation_strips_any_first_topic_segment(self):
        for prefix in ("z2m","bridge","example-base"):
            source={"FARBSPIEL_TOPIC_"+lamp.upper():prefix+"/example/light/"+lamp for lamp in ("up","down")}
            self.assertEqual(f.runtime_options(source)["devices"],[{"z2m":"example/light/up"},{"z2m":"example/light/down"}])
        self.assertEqual(f.runtime_options({"FARBSPIEL_TOPIC_UP":"example-up","FARBSPIEL_TOPIC_DOWN":"example-down"})["devices"],
                         [{"z2m":"example-up"},{"z2m":"example-down"}])

    def test_failed_migration_backup_never_replaces_v1_state(self):
        data=dict(settings={k:("warm" if k=="end" else f.DEFAULTS[k]) for k in f.LEGACY_FIELDS},last_end=None)
        path=self.root/"settings.json"
        original=json.dumps(data).encode();path.write_bytes(original)
        c=f.Controller(self.client,self.root,self.clock)
        c.configure({"round":100})
        with mock.patch.object(f.os,"link",side_effect=OSError("synthetic")),contextlib.redirect_stderr(io.StringIO()) as logs:
            c.tick()
        self.assertEqual(path.read_bytes(),original)
        self.assertEqual(c.settings["round"],100)
        self.assertEqual(logs.getvalue(),"farbspiel: state persistence failed\n")
        self.assertEqual(list(self.root.glob(".settings-*")),[])

    def test_atomic_snapshot_failures_leave_complete_json_and_accepted_memory(self):
        self.c.configure({"brightness":20});self.c.tick()
        original=(self.root/"settings.json").read_bytes()
        for failure in ("file_fsync","replace","directory_fsync"):
            (self.root/"settings.json").write_bytes(original)
            # Each injection starts a separate failure streak, not a retry
            # before the previous failure's backoff has elapsed.
            self.c = f.Controller(self.client, self.root, self.clock)
            self.client.controller = self.c
            self.c.configure({"brightness":30})
            real_sync=f.os.fsync
            count=0

            def fsync(fd):
                nonlocal count
                count+=1
                if count==(1 if failure=="file_fsync" else 2):
                    raise OSError("synthetic")
                return real_sync(fd)

            with contextlib.ExitStack() as stack:
                if failure=="replace":stack.enter_context(mock.patch.object(f.os,"replace",side_effect=OSError("synthetic")))
                else:stack.enter_context(mock.patch.object(f.os,"fsync",side_effect=fsync))
                logs=stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
                self.c.tick()
            saved=json.loads((self.root/"settings.json").read_bytes())
            self.assertEqual(saved["settings"]["brightness"],30 if failure=="directory_fsync" else 20)
            self.assertEqual(self.c.settings["brightness"],30)
            self.assertEqual(logs.getvalue(),"farbspiel: state persistence failed\n")
            self.assertEqual(list(self.root.glob(".settings-*")),[])


class LibraryIntegrationTests(unittest.TestCase):
    setUp = ControllerTests.setUp
    payloads = ControllerTests.payloads
    advance = ControllerTests.advance

    @staticmethod
    def recipe(still=False):
        return dict(name="Test scene", kind="still" if still else "moving",
                    colours=[dict(ct=270), dict(ct=370)] if still else
                            [dict(hue=30, sat=70, position=0), dict(ct=370, position=.5)],
                    tempo=None if still else 40, bri=45, transition=0 if still else 100,
                    plays="loop", direction="forward")

    def write(self, route, **value):
        return self.c.library_request("/api/" + route, dict(contract_version=2, **value))

    def create(self):
        code, result = self.write("scenes/create", scene=self.recipe())
        self.assertEqual(code, 201)
        self.assertEqual(result["status"], self.c.status())
        return result["id"]

    def test_success_projection_exactly_matches_applied_status(self):
        pid = self.create()
        self.c.configure(dict(contract_version=2, program=pid, transition=33, plays="pingpong"))
        self.c.start(); self.c.tick()
        for route, value in (("scenes/update", dict(id=pid, scene=self.recipe(True))),
                             ("scenes/update", dict(id=pid, scene=self.recipe())),
                             ("scenes/delete", dict(id=pid)),
                             ("scenes/override", dict(id="rainbow", scene=self.recipe(True))),
                             ("scenes/reset", dict(id="rainbow")),
                             ("scenes/hide", dict(id="rainbow")),
                             ("scenes/restore", dict(id="rainbow")),
                             ("chosen", dict(chosen="6"))):
            with self.subTest(route=route):
                code, status = self.write(route, **value)
                self.assertEqual(code, 200)
                self.assertEqual(status, self.c.status())
                for key, item in status["lights"][0]["playback"].items():
                    self.assertEqual(item, status[key])
        self.assertFalse(self.c.running)
        self.assertIsNone(self.c.started_at)
        self.assertIsNone(self.c.end_mono)
        self.assertIsNone(self.c.sent)

    def page_library_fixture(self):
        # Supply real controller replies, then require the page's actual DOM
        # handlers to produce the exact requests accepted by that controller.
        base, steps = self.c.status(), []
        def step(route, **body):
            value = dict(body, expect=self.c.status()["library_revision"])
            code, reply = self.write(route, **value)
            self.assertIn(code, (200, 201))
            steps.append(dict(path="/api/" + route, body=dict(value, contract_version=2), reply=reply))
            return reply
        step("chosen", chosen="2")
        favourites = deepcopy(self.c.status()["favourites"])
        favourites[0]["name"] = "Lesen"
        step("favourites", favourites=deepcopy(favourites))
        scene = dict(name="Entwurf", kind="moving", colours=[dict(ct=270, position=0), dict(ct=370, position=.5)],
                     tempo=48, bri=80, transition=100, plays="loop", direction="forward")
        own = step("scenes/create", scene=deepcopy(scene))["id"]
        scene["name"] = "Entwurf zwei"
        step("scenes/update", id=own, scene=scene)
        favourites[0]["name"] = "Abend"
        step("favourites", favourites=favourites)
        rainbow = next(p for p in self.c.status()["programs"] if p["id"] == "rainbow")
        step("scenes/override", id="rainbow", scene=dict(name="Regen", **{k:deepcopy(rainbow[k]) for k in f.lib.RECIPE_KEYS}))
        step("scenes/reset", id="rainbow")
        step("scenes/hide", id="rainbow")
        step("scenes/restore", id="rainbow")
        step("scenes/delete", id=own)
        foreign = self.write("chosen", chosen="3")[1]
        step("chosen", chosen="4")
        step("chosen", chosen="5")
        overtaken = self.write("chosen", chosen="6")[1]
        return dict(base=base, steps=steps, foreign=foreign, overtaken=overtaken)

    def test_page_library_editors_preserve_drafts_and_rebase_only_confirmed_own_writes(self):
        fixture = json.dumps(self.page_library_fixture())
        for mode, expected in (
            ([], dict(requests=12, ct_roundtrips=348)),
            (["foreign-lock"], dict(regression="foreign-lock", requests=1)),
            (["visibility-draft"], dict(regression="visibility-draft", requests=2)),
        ):
            with self.subTest(mode=mode):
                result = subprocess.run(["node", str(ROOT / "tests/page-library-editor.cjs"),
                                         str(ROOT / "service/farbspiel-page.html"), *mode],
                                        input=fixture, text=True, capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), expected)

    def test_effective_own_recipe_runs_and_factory_remains_immutable(self):
        factory = deepcopy(f.PROGRAMS)
        pid = self.create()
        self.c.configure(dict(contract_version=2, program=pid, duration=0, transition=0))
        self.c.start(); self.c.tick()
        self.assertEqual(self.c.sent["program"], pid)
        self.assertEqual(self.c.sent["up"], dict(hue=30, sat=70))
        phase = self.c.phase
        self.write("scenes/update", id=pid, scene=self.recipe(True))
        self.assertTrue(self.c.running)
        self.assertEqual(self.c.phase, phase)
        self.advance(1)
        self.assertEqual(self.c.sent["up"], dict(ct=270))
        self.write("scenes/override", id="party", scene=self.recipe(True))
        self.c.configure(dict(program="party"))
        self.advance(1)
        self.assertEqual(self.c.sent["up"], dict(ct=270))
        self.assertEqual(f.PROGRAMS, factory)
        self.assertEqual(self.c.settings["transition"], 0)
        loaded = f.Controller(self.client, self.root, self.clock)
        self.assertFalse(loaded.running)
        self.assertEqual(loaded.status()["programs"], self.c.status()["programs"])

    def test_removal_clears_unselected_sent_and_selected_stops_without_look(self):
        for route, pid in (("scenes/hide", "party"), ("scenes/delete", self.create())):
            self.c.configure(dict(contract_version=2, program=pid))
            self.c.start(); self.advance(1)
            self.c.configure(dict(program="rainbow"))
            self.assertEqual(self.c.sent["program"], pid)
            self.assertEqual(self.write(route, id=pid)[0], 200)
            self.assertIsNone(self.c.sent)
            self.assertTrue(self.c.running)
        self.c.tick()
        self.assertEqual(self.write("scenes/hide", id="rainbow")[0], 200)
        self.assertFalse(self.c.running)
        self.assertIsNone(self.c.pending)
        self.assertIsNone(self.c.foreign)
        self.assertEqual(self.c.last_end["look"], "none")
        for pid in [p["id"] for p in self.c.status()["programs"]]:
            self.write("scenes/hide", id=pid)
        self.assertEqual(self.c.status()["programs"], [])
        with self.assertRaises(ValueError):
            self.c.start()
        with self.assertRaises(ValueError):
            self.c.configure(dict(program="rainbow"))

    def test_default_intent_captures_choice_for_repeat_and_reconnect(self):
        self.c.stop("warm")
        self.write("chosen", chosen="6")
        self.c.tick()
        self.assertEqual(self.payloads(), [dict(state="ON", brightness=200, color_temp=370, transition=2)] * 2)
        self.advance(1)
        self.assertEqual(self.payloads()[-2:], self.payloads()[:2])
        self.c.stop(dict(contract_version=2, look="default")); self.advance(1)
        amber = dict(state="ON", brightness=200, color=dict(hue=30, saturation=70), transition=2)
        self.assertEqual(self.payloads()[-2:], [amber] * 2)
        self.c.configure(dict(duration=15))
        self.c.start(); self.c.connection(False)
        self.clock.advance(900); self.c.status()
        self.write("chosen", chosen="1")
        self.c.connection(True); self.c.tick()
        self.assertEqual(self.payloads()[-2:], [amber] * 2)

    def test_failed_library_has_no_selection_lamp_or_revision_effect_and_consumes_op(self):
        pid = self.create()
        self.c.configure(dict(contract_version=2, program=pid)); self.c.start(); self.c.tick()
        before = self.c.status()
        operation = ("a" * 16, 1)
        with mock.patch.object(self.c.store, "write", side_effect=f.lib.SnapshotFailure()), contextlib.redirect_stderr(io.StringIO()):
            result = self.c.library_request("/api/scenes/delete", dict(contract_version=2, id=pid), operation)
        self.assertEqual(result, (500, dict(error="persistence_failed")))
        self.assertEqual(self.c.status(), before)
        self.assertEqual(self.c.library_request("/api/chosen", dict(contract_version=2, chosen="1"), operation),
                         (409, dict(error="stale")))

    def test_slow_library_write_with_brightness_press_every_50ms_commits_once(self):
        entered, release = threading.Event(), threading.Event()
        writes, result = [], []
        original = self.c.store.write
        def slow(snapshot):
            writes.append(deepcopy(snapshot))
            original(snapshot)
            entered.set()
            if not release.wait(5):
                raise AssertionError("write barrier not released")
        with mock.patch.object(self.c.store, "write", side_effect=slow):
            thread = threading.Thread(target=lambda: result.append(self.write("chosen", chosen="1")))
            thread.start()
            try:
                self.assertTrue(entered.wait(5))
                for brightness in range(10, 30):
                    self.clock.advance(.05)
                    self.c.configure(dict(brightness=brightness))
                    self.assertTrue(self.c.status()["library_pending"])
                    self.c.tick()  # Background writer must use try-lock.
                self.assertEqual(self.c.status()["chosen"], "4")
            finally:
                release.set(); thread.join(5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(result[0][0], 200)
        self.assertEqual(len(writes), 1)
        self.assertEqual(self.c.settings["brightness"], 29)
        self.assertTrue(self.c.dirty)
        self.c.tick()
        self.assertFalse(self.c.dirty)
        saved = json.loads((self.root / "settings.json").read_bytes())
        self.assertEqual(saved["settings"]["brightness"], 29)
        self.assertEqual(saved["chosen"], "1")

    def test_due_timer_precedes_selection_repair_while_library_write_is_pending(self):
        pid = self.create()
        self.c.configure(dict(contract_version=2, program=pid, duration=1))
        self.c.start()
        write = self.c.store.write
        calls = []
        def save(snapshot):
            calls.append(snapshot)
            write(snapshot)
            if len(calls) == 1:
                self.clock.advance(60)
        with mock.patch.object(self.c.store, "write", side_effect=save):
            code, status = self.write("scenes/delete", id=pid)
        self.assertEqual(code, 200)
        self.assertEqual(len(calls), 2)
        self.assertEqual(status["last_end"]["reason"], "timer")
        self.assertFalse(status["running"])
        self.assertIsNone(self.c.pending)
        self.assertEqual(status, self.c.status())

    def test_final_save_has_bounded_writer_wait_and_retries_current_shutdown_state(self):
        self.c.start(); self.c.shutdown()
        self.c.store.writer.acquire()
        try:
            self.c._save(timeout=.01)
            self.assertTrue(self.c.dirty)
            self.assertFalse((self.root / "settings.json").exists())
        finally:
            self.c.store.writer.release()
        self.c._save(timeout=1)
        self.assertFalse(self.c.dirty)
        saved = json.loads((self.root / "settings.json").read_bytes())
        self.assertEqual(saved["last_end"]["reason"], "shutdown")

    def test_worker_shutdown_spends_only_remaining_budget_waiting_for_held_writer(self):
        # The pending look consumes one second of the shared two-second drain.
        # A controlled lock timeout proves _work passes the remaining budget,
        # without making a functional assertion depend on machine speed.
        self.c.start(); self.c.last_look = self.clock.now; self.c.shutdown()
        self.c.sleep = self.clock.advance
        writer, clock, waits = self.c.store.writer, self.clock, []
        class HeldWriter:
            def acquire(self, *, blocking=True, timeout=None):
                if timeout is not None:
                    waits.append(timeout)
                    clock.advance(timeout)
                return writer.acquire(blocking=False)
            def release(self):
                writer.release()
        writer.acquire()
        try:
            with mock.patch.object(self.c.store, "writer", HeldWriter()):
                self.c._work()
            self.assertEqual(waits, [1.0])
            self.assertEqual(self.clock.now, 2.0)
            self.assertTrue(self.c.dirty)
            self.assertFalse((self.root / "settings.json").exists())
            self.assertEqual(len(self.client.sent), 2)
        finally:
            writer.release()
        self.c._save(timeout=1)
        self.assertFalse(self.c.dirty)
        saved = json.loads((self.root / "settings.json").read_bytes())
        self.assertEqual(saved["last_end"]["reason"], "shutdown")

    def test_legacy_press_refuses_own_scene_without_changing_settings_or_playback(self):
        pid = self.create()
        for selected in ("rainbow", pid):
            self.c.configure(dict(contract_version=2, program=selected))
            self.c.start(); self.c.tick()
            before = self.c.status()
            with self.assertRaises(ValueError):
                self.c.configure(dict(program=pid, brightness=50))
            self.assertEqual(self.c.status(), before)
        # Explicit v2 still accepts the same existing own id.
        self.c.configure(dict(contract_version=2, program=pid, brightness=50))
        self.assertEqual(self.c.settings["program"], pid)
        self.assertEqual(self.c.settings["brightness"], 50)

    def test_read_only_background_and_repair_back_off_and_log_once_until_recovery(self):
        for repair in (False, True):
            with self.subTest(repair=repair):
                root = self.root / str(repair)
                root.mkdir()
                clock = Clock()
                controller = f.Controller(self.client, root, clock)
                controller.library.repair_pending = repair
                if not repair:
                    controller.configure(dict(brightness=20))
                root.chmod(0o500)
                try:
                    with contextlib.redirect_stderr(io.StringIO()) as logs, mock.patch.object(
                            controller.store, "write", wraps=controller.store.write) as writes:
                        if repair:
                            self.assertFalse(controller.library.repair(blocking=False))
                        controller.tick()
                        self.assertEqual(writes.call_count, 1)
                        self.assertEqual(controller._wait_timeout(), 1)
                        for attempt, delay in enumerate((1, 2, 4, 8, 16, 32, 60, 60), 2):
                            self.assertEqual(controller._wait_timeout(), delay)
                            # Settings and wakeups cannot cancel the backoff.
                            for brightness in range(10, 20):
                                controller.configure(dict(brightness=brightness))
                                controller.tick()
                            clock.advance(delay / 2); controller.tick()
                            self.assertEqual(writes.call_count, attempt - 1)
                            clock.advance(delay / 2); controller.tick()
                            self.assertEqual(writes.call_count, attempt)
                        self.assertEqual(logs.getvalue(), "farbspiel: state persistence failed\n")
                        self.assertTrue(controller.dirty)
                        self.assertEqual(controller.library.repair_pending, repair)
                        root.chmod(0o700)
                        clock.advance(controller._wait_timeout()); controller.tick()
                        self.assertEqual(writes.call_count, 10)
                        self.assertFalse(controller.dirty)
                        self.assertFalse(controller.library.repair_pending)
                        self.assertEqual(logs.getvalue(), "farbspiel: state persistence failed\nfarbspiel: state persistence recovered\n")
                        saved = json.loads((root / "settings.json").read_bytes())
                        self.assertEqual(saved["settings"]["brightness"], 19)
                        root.chmod(0o500)
                        controller.configure(dict(brightness=30)); controller.tick()
                        self.assertEqual(controller._wait_timeout(), 1)
                        self.assertEqual(logs.getvalue().count("state persistence failed"), 2)
                finally:
                    root.chmod(0o700)

    def test_busy_background_writer_retries_at_50ms_without_failure_backoff(self):
        self.c.connection(False)
        self.c.configure(dict(brightness=20))
        self.assertEqual(self.c._wait_timeout(), 0)
        self.c.store.writer.acquire()
        try:
            with contextlib.redirect_stderr(io.StringIO()) as logs:
                self.c.tick()
            self.assertEqual(logs.getvalue(), "")
            self.assertEqual(self.c._wait_timeout(), .05)
            self.assertEqual(self.c.library.retry_delay, 1)
        finally:
            self.c.store.writer.release()
        self.c.tick()
        self.assertFalse(self.c.dirty)


class RuntimeOptionsTests(unittest.TestCase):
    def test_defaults_are_loopback_and_generic(self):
        options = f.runtime_options({})
        self.assertEqual(options["addresses"], ("127.0.0.1",))
        self.assertEqual(options["hosts"], frozenset(("127.0.0.1", "127.0.0.1:8766", "localhost", "localhost:8766")))
        self.assertEqual(tuple(map(str, options["networks"])), ("127.0.0.0/8", "::1/128"))
        self.assertIsNone(options["mqtt_host"])
        self.assertEqual(options["mqtt_port"], 1883)
        self.assertEqual(options["topics"], {"up": "z2m/example/light/pendant-up", "down": "z2m/example/light/pendant-down"})
        with mock.patch.object(f, "NETWORKS", options["networks"]):
            for peer in ("192.0.2.10", "198.51.100.77", "203.0.113.8"):
                self.assertFalse(f.allowed_peer(peer))

    def test_explicit_options_keep_boundary_checks(self):
        options = f.runtime_options({
            "FARBSPIEL_LISTEN_ADDRESSES": "127.0.0.1,192.0.2.10", "FARBSPIEL_PORT": "9876",
            "FARBSPIEL_ALLOWED_HOSTS": "lights.example.invalid,192.0.2.10:9876",
            "FARBSPIEL_ALLOWED_NETWORKS": "127.0.0.0/8,192.0.2.0/24",
            "FARBSPIEL_MQTT_HOST": "broker.example.invalid", "FARBSPIEL_MQTT_PORT": "1884",
            "FARBSPIEL_TOPIC_UP": "z2m/example/light/upper", "FARBSPIEL_TOPIC_DOWN": "z2m/example/light/lower",
            "FARBSPIEL_STATE_DIRECTORY": "/tmp/controller-state",
            "FARBSPIEL_MQTT_CREDENTIALS_FILE": "/tmp/controller-credentials"})
        self.assertEqual(options["addresses"], ("127.0.0.1", "192.0.2.10"))
        self.assertEqual((options["port"], options["mqtt_port"]), (9876, 1884))
        self.assertEqual(options["mqtt_host"], "broker.example.invalid")
        self.assertEqual(options["state_dir"], Path("/tmp/controller-state"))
        self.assertEqual(options["credentials_file"], Path("/tmp/controller-credentials"))
        self.assertEqual(options["topics"], {"up": "z2m/example/light/upper", "down": "z2m/example/light/lower"})
        with mock.patch.multiple(f, NETWORKS=options["networks"], ALLOWED_HOSTS=options["hosts"]):
            self.assertTrue(f.allowed_peer("192.0.2.99"))
            self.assertFalse(f.allowed_peer("198.51.100.99"))
            from email.message import Message
            headers = Message()
            headers["Host"] = "lights.example.invalid:9876"
            headers["Origin"] = "http://lights.example.invalid:9876"
            self.assertTrue(f.allowed_request(headers))
            headers.replace_header("Origin", "http://lights.example.invalid")
            self.assertFalse(f.allowed_request(headers))

    def test_bad_options_fail_before_file_or_device_access(self):
        cases = {
            "FARBSPIEL_LISTEN_ADDRESSES": ("", "localhost", "::1", "127.0.0.1,", "127.0.0.1,127.0.0.1"),
            "FARBSPIEL_PORT": ("0", "65536", "-1", "8.0", ""),
            "FARBSPIEL_ALLOWED_HOSTS": ("", "*", "http://localhost", "localhost:0", "localhost:65536", "localhost/path"),
            "FARBSPIEL_ALLOWED_NETWORKS": ("", "localhost", "192.0.2.1/24"),
            "FARBSPIEL_MQTT_HOST": ("", "0.0.0.0", "broker:1883", "bad/name"),
            "FARBSPIEL_MQTT_PORT": ("0", "65536", ""),
            "FARBSPIEL_TOPIC_UP": ("", "bad/+", "bad/#", "bad/\n", "bad/", "z2m/example/light/pendant-down"),
            "FARBSPIEL_STATE_DIRECTORY": ("", "relative"),
            "FARBSPIEL_MQTT_CREDENTIALS_FILE": ("", "relative"),
        }
        for key, values in cases.items():
            for value in values:
                with self.subTest(key=key, value=value), mock.patch.dict(os.environ, {key: value}, clear=True), \
                        mock.patch.object(f, "load_page") as page, mock.patch.object(f, "MQTT") as mqtt:
                    with self.assertRaises(ValueError):
                        f.serve()
                    page.assert_not_called()
                    mqtt.assert_not_called()

    def test_checkout_assets_need_no_deployment_environment(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            page, csp = f.load_page()
            self.assertEqual(page, (ROOT / "service/farbspiel-page.html").read_bytes())
            self.assertIn("script-src 'sha256-", csp)
            self.assertEqual(f.load_scene(), (None, None))


class CredentialTests(unittest.TestCase):
    def test_explicit_broker_configuration_replaces_file_host(self):
        text = "MQTT_HOST=127.0.0.1\nMQTT_USER=fixture\nMQTT_PASS=fixture"
        for host in ("192.0.2.10", "broker.example.invalid", "::1"):
            self.assertEqual(f.credentials(text, host), (host, "fixture", "fixture"))
        for host in ("", "0.0.0.0", "::", "224.0.0.1", "broker:1883", "bad/name", "-bad"):
            with self.subTest(host=host), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(ValueError):
                f.credentials(text, host)

    def test_shell_env_parser_does_not_execute_or_expand(self):
        for host in ("localhost", "127.0.0.1", "127.5.6.7", "::1"):
            value = f.credentials('# comment\n\nexport MQTT_USER=fixture # comment\nMQTT_PASS=\'$(false) `false` $VAR\'\nMQTT_HOST="' + host + '"\n')
            self.assertEqual(value, (host, "fixture", "$(false) `false` $VAR"))
        self.assertEqual(f.credentials('MQTT_USER="fixture user"\nMQTT_PASS=fixture-pass')[0], "127.0.0.1")

    def test_bad_credentials_have_fixed_error_without_values(self):
        for text in ("", "MQTT_USER=x", 'MQTT_USER=x\nMQTT_PASS="broken',
                     *('MQTT_USER=fixture\nMQTT_PASS=sensitive-fixture\nMQTT_HOST=' + host
                       for host in ("192.0.2.12", "example.invalid", "0.0.0.0", "198.51.100.77", "127.0.0.1:1883"))):
            with self.subTest(text=text), contextlib.redirect_stderr(io.StringIO()) as logs:
                with self.assertRaisesRegex(ValueError, "^farbspiel: credential configuration invalid$"):
                    f.credentials(text)
                self.assertEqual(logs.getvalue(), "farbspiel: credential configuration invalid\n")

    def test_hash_is_literal_inside_values_and_comment_after_whitespace(self):
        for value, expected in (("ab#cd", "ab#cd"), ("#fixture", "#fixture"),
                                ("ab#cd # ignored ' quote", "ab#cd"),
                                ("'ab # cd' # ignored", "ab # cd"), ('"ab # cd"', "ab # cd"),
                                (r"ab\ #cd", "ab #cd"), (r"ab\#cd", "ab#cd")):
            with self.subTest(value=value):
                self.assertEqual(f.credentials("MQTT_USER=fixture\nMQTT_PASS=" + value)[2], expected)


class MQTTTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.client = Client(self.clock)
        self.client.disable_logger = mock.Mock()
        self.client.max_queued_messages_set = mock.Mock()
        self.client.username_pw_set = mock.Mock()
        self.client.reconnect_delay_set = mock.Mock()
        self.client.connect_async = mock.Mock()
        self.client.subscribe = mock.Mock(return_value=(0, 42))
        self.constructor = mock.Mock(return_value=self.client)
        self.module = SimpleNamespace(Client=self.constructor, MQTTv5=5,
                                      CallbackAPIVersion=SimpleNamespace(VERSION2=2),
                                      SubscribeOptions=lambda **kwargs: SimpleNamespace(**kwargs))
        self.controller = mock.Mock()
        self.mqtt = f.MQTT(("127.0.0.1", "fixture-user", "fixture-pass"), lambda client: self.controller, self.module)

    def connect(self, reason=0, properties=None):
        self.mqtt.on_connect(self.client, None, None, SimpleNamespace(value=reason), properties)

    def test_v5_current_callbacks_clean_start_keepalive_no_local_and_suback(self):
        self.constructor.assert_called_once_with(callback_api_version=2, protocol=5, reconnect_on_failure=True)
        self.client.connect_async.assert_called_once_with("127.0.0.1", port=1883, keepalive=30, clean_start=True)
        self.client.reconnect_delay_set.assert_called_once_with(min_delay=1, max_delay=2)
        self.connect()
        self.controller.connection.assert_called_with(False)
        subscriptions = self.client.subscribe.call_args[0][0]
        self.assertEqual({topic for topic, opts in subscriptions},
                         {base + suffix for base in f.TOPICS.values() for suffix in ("/set/#", "/availability")})
        self.assertTrue(all(opts.noLocal and opts.qos == 0 for topic, opts in subscriptions))
        self.mqtt.on_subscribe(self.client, None, 42, [SimpleNamespace(value=0)] * 4, None)
        self.controller.connection.assert_called_with(True)
        self.client.on_disconnect(None, None, None, None, None)
        self.controller.connection.assert_called_with(False)

    def test_connack_suback_failures_never_allow_loop(self):
        for reason in (128, 132, 135):
            self.connect(reason)
            self.controller.connection.assert_called_with(False)
        self.connect(properties=SimpleNamespace(WildcardSubscriptionAvailable=0))
        self.controller.connection.assert_called_with(False)
        for reasons in ([0, 0, 128, 0], [0, 0, 158, 0], [], [0], [0, 0, 1, 0]):
            self.connect()
            self.mqtt.on_subscribe(self.client, None, 42, reasons, None)
            self.controller.connection.assert_called_with(False)
        self.client.subscribe.return_value = (1, 42)
        self.connect()
        self.mqtt.on_subscribe(self.client, None, 42, [0] * 4, None)
        self.controller.connection.assert_called_with(False)

    def test_own_commands_not_echoed_and_retained_forwarded(self):
        with tempfile.TemporaryDirectory() as directory:
            controller = f.Controller(self.client, directory, self.clock)
            self.mqtt.controller = self.client.controller = controller
            self.connect()
            self.mqtt.on_subscribe(self.client, None, 42, [0] * 4, None)
            subscriptions = self.client.subscribe.call_args[0][0]

            def broker():
                _, topic, payload = self.client.sent[-1]
                for subscribed, options in subscriptions:
                    if subscribed == topic + "/#" and not options.noLocal:
                        self.client.on_message(None, None, SimpleNamespace(
                            topic=topic, payload=json.dumps(payload).encode(), retain=False))

            self.client.hook = broker
            controller.start()
            controller.tick()
            self.clock.advance(2)
            controller.tick()
            self.assertTrue(controller.running)
            self.assertEqual(len(self.client.sent), 4)
            topic, payload = self.client.sent[-1][1:]
            self.client.on_message(None, None, SimpleNamespace(topic=topic, payload=b"OFF", retain=True))
            self.assertTrue(controller.running)
            # Identical colour from another publisher is still a foreign command.
            self.client.on_message(None, None, SimpleNamespace(
                topic=topic, payload=json.dumps(payload).encode(), retain=False))
            self.assertFalse(controller.running)
            self.assertEqual(controller.last_end["reason"], "foreign")


class HTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.root = Path(cls.directory.name)
        fixture = cls.root / "page.html"
        fixture.write_bytes(FIXTURE)
        cls.page, cls.csp = f.load_page(fixture)
        cls.server = SimpleNamespace(page=cls.page, csp=cls.csp)

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def setUp(self):
        networks = tuple(map(f.ipaddress.ip_network, ("127.0.0.0/8", "::1/128", "192.0.2.0/24", "198.51.100.0/24")))
        self.network_patch = mock.patch.object(f, "NETWORKS", networks)
        self.network_patch.start()
        self.addCleanup(self.network_patch.stop)
        self.clock = Clock()
        self.client = Client(self.clock)
        self.controller = f.Controller(self.client, self.root, self.clock)
        self.server.controller = self.controller
        self.server.scene = SCENE
        self.server.scene_etag = '"' + hashlib.sha256(SCENE).hexdigest() + '"'

    def request(self, method="GET", path="/api/status", body=b"", headers=None, peer="127.0.0.1",
                send=None, settimeout=None):
        if headers is None:
            headers = [("Host", "localhost:8766")]
            if method == "POST":
                headers += [("X-Farbspiel", "1"), ("Content-Type", "application/json"), ("Content-Length", str(len(body)))]
        raw = (method + " " + path + " HTTP/1.1\r\n" + "".join(
            key + ": " + value + "\r\n" for key, value in headers) + "\r\n").encode() + body
        output = io.BytesIO()
        request = SimpleNamespace(settimeout=settimeout or (lambda seconds: None),
                                  makefile=lambda mode, *args: io.BytesIO(raw),
                                  sendall=(lambda data: send(data, output)) if send else output.write)
        f.Handler(request, (peer, 12345), self.server)
        self.wire_response = output.getvalue()
        response = http.client.HTTPResponse(SimpleNamespace(makefile=lambda *args: io.BytesIO(output.getvalue())))
        response.begin()
        return response.status, dict(response.getheaders()), response.read()

    def post(self, path, value, operation=None):
        body = json.dumps(value).encode()
        headers = [("Host", "localhost:8766"), ("X-Farbspiel", "1"),
                   ("Content-Type", "application/json"), ("Content-Length", str(len(body)))]
        if operation is not None:
            headers += [("X-Farbspiel-Op", value) for value in
                        (operation if isinstance(operation, list) else [operation])]
        return self.request("POST", path, body, headers)

    def test_library_http_exact_routes_limits_parser_and_durable_create_envelope(self):
        value = dict(contract_version=2, scene=LibraryIntegrationTests.recipe())
        raw = json.dumps(value).encode()
        code, headers, body = self.request("POST", "/api/scenes/create", raw + b" " * (4096-len(raw)))
        self.assertEqual(code, 201)
        result = json.loads(body)
        self.assertEqual(set(result), {"id", "status"})
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(body, json.dumps(result, allow_nan=False, ensure_ascii=True).encode())
        saved = f.Controller(self.client, self.root, self.clock).status()
        self.assertEqual(saved["programs"], result["status"]["programs"])
        self.assertEqual(saved["library_revision"], 1)
        for path in f.lib.ROUTES:
            self.assertEqual(self.request("GET", path)[0], 404)
        for raw in (b'{"contract_version":2,"chosen":"1","chosen":"2"}', b'[]', b'null',
                    b'{"contract_version":2,"chosen":NaN}', b'\xff', b'{"contract_version":2,"chosen":"1"}' + b" "*4096):
            code, _, body = self.request("POST", "/api/chosen", raw)
            self.assertEqual((code, json.loads(body)), (400, dict(error="bad_request")))
        self.assertEqual(self.controller.status()["library_revision"], 1)
        for path in ("/api/chosen/", "/api/Chosen", "/api/scenes/create/", "/api/scenes%2fcreate"):
            self.assertEqual(self.request("POST", path, b'{}')[0], 404)
        for path in ("/api/chosen?", "/api/chosen#fragment"):
            self.assertEqual(self.request("POST", path, b'{}')[0], 400)
        operation = "b"*16 + ".1"
        malformed = b'{"contract_version":2,"chosen":"1","chosen":"2"}'
        base = [("Host","localhost:8766"),("X-Farbspiel","1"),("Content-Type","application/json"),("X-Farbspiel-Op",operation)]
        self.assertEqual(self.request("POST", "/api/chosen", malformed, headers=base+[("Content-Length",str(len(malformed)))])[0],400)
        self.assertEqual(self.post("/api/chosen", dict(contract_version=2, chosen="2", expect=1), operation)[0],200)
        self.assertEqual(self.post("/api/scenes/reset", dict(contract_version=2, id="rainbow"), operation)[0],409)
        self.assertEqual(self.post("/api/settings", dict(brightness=10), operation)[0],200)

    def test_v2_writes_routing_versions_and_consumed_semantic_refusals(self):
        self.controller.connection(True)
        code,_,body=self.post("/api/settings",dict(contract_version=2,program="party",round=2,brightness=1,offset=359,duration=1))
        self.assertEqual(code,200)
        status=json.loads(body)
        self.assertEqual(status["contract_version"],2)
        self.assertEqual(status["settings"]["transition"],0)
        self.assertEqual(self.post("/api/start",dict(contract_version=2,light="pendant"))[0],200)
        self.assertEqual(self.post("/api/stop",dict(contract_version=2,light="pendant",look="default"))[0],200)
        self.assertEqual(self.controller.last_end["look"],"default")
        for i,(path,value) in enumerate((("/api/settings",{"transition":25}),("/api/start",{"light":"pendant"}),
                                      ("/api/stop",{"look":"default"}),
                                      ("/api/stop",{"look":"off","light":"pendant"}),
                                      ("/api/settings",{"contract_version":2.0}),
                                      ("/api/start",{"contract_version":2,"light":"other"}),
                                      ("/api/stop",{"contract_version":2,"look":"off","extra":1}))):
            operation="0123456789abcdef."+str(i+1)
            self.assertEqual(self.post(path,value,operation)[0],400)
            self.assertEqual(self.post(path,value,operation)[0],409)
        self.assertEqual(self.post("/api/stop",{"look":"warm"})[0],200)
        self.assertEqual(self.controller.last_end["look"],"default")
        before=self.controller.settings.copy()
        for route in ("create","update","delete","override","reset","hide","restore"):
            self.assertEqual(self.post("/api/scenes/"+route,{"contract_version":2})[0],400)
        for route in ("favourites","chosen"):
            self.assertEqual(self.post("/api/"+route,{"contract_version":2})[0],400)
        self.assertEqual(self.controller.settings,before)

    def test_delayed_start_after_newer_stop_is_stale_and_publishes_nothing(self):
        self.controller.connection(True)
        self.assertEqual(self.post("/api/stop", dict(look="off"), "0123456789abcdef.2")[0], 200)
        before = self.controller.status()
        code, _, body = self.post("/api/start", {}, "0123456789abcdef.1")
        self.assertEqual((code, json.loads(body)), (409, dict(error="stale")))
        self.assertEqual(self.controller.status(), before)
        self.assertEqual(self.client.sent, [])
        self.controller.tick()
        self.assertEqual([entry[2] for entry in self.client.sent], [f.LOOKS["off"]] * 2)

    def test_delayed_settings_do_not_change_or_publish(self):
        self.controller.connection(True)
        self.assertEqual(self.post("/api/start", {})[0], 200)
        self.controller.tick()
        self.post("/api/settings", dict(brightness=50), "0123456789abcdef.2")
        before = self.controller.status()
        sent = self.client.sent.copy()
        for number in (1, 2):
            code, _, body = self.post("/api/settings", dict(brightness=99), "0123456789abcdef." + str(number))
            self.assertEqual((code, json.loads(body)), (409, dict(error="stale")))
            self.assertEqual(self.controller.status(), before)
            self.assertEqual(self.client.sent, sent)

    def test_operation_kinds_and_clients_are_independent_and_header_is_optional(self):
        self.controller.connection(True)
        self.assertEqual(self.post("/api/stop", dict(look="off"), "0123456789abcdef.9")[0], 200)
        self.assertEqual(self.post("/api/settings", dict(round=24), "0123456789abcdef.1")[0], 200)
        self.assertEqual(self.post("/api/start", {}, "fedcba9876543210.1")[0], 200)
        self.assertEqual(self.post("/api/start", {}, "0123456789abcdef.1")[0], 409)
        self.assertEqual(self.post("/api/settings", dict(round=8), "fedcba9876543210.1")[0], 200)
        self.assertEqual(self.post("/api/settings", dict(round=16))[0], 200)
        self.assertEqual(self.post("/api/settings", dict(round=8), "0123456789abcdef.1")[0], 409)
        self.assertEqual(self.controller.settings["round"], 16)
        self.assertEqual(self.post("/api/stop", dict(look="off"))[0], 200)
        self.assertFalse(self.controller.running)

    def test_operation_client_limit_evicts_oldest_and_access_refreshes_lru(self):
        for number in range(32):
            operation = format(number, "016x") + ".2"
            self.assertEqual(self.post("/api/settings", {}, operation)[0], 200)
        self.assertEqual(len(self.controller.operations), 32)
        self.assertEqual(self.post("/api/settings", {}, "0000000000000020.2")[0], 200)
        self.assertEqual(len(self.controller.operations), 32)
        # The 33rd client evicts id 0, whose smaller counter is accepted again.
        self.assertEqual(self.post("/api/settings", {}, "0000000000000000.1")[0], 200)
        self.assertEqual(self.post("/api/settings", {}, "0000000000000002.1")[0], 409)
        # Even a stale access refreshes id 2; 31 more new clients evict id 0.
        for number in range(33, 64):
            self.assertEqual(self.post("/api/settings", {}, format(number, "016x") + ".2")[0], 200)
        self.assertEqual(self.post("/api/settings", {}, "0000000000000002.1")[0], 409)
        self.assertEqual(self.post("/api/settings", {}, "0000000000000000.1")[0], 200)
        self.assertEqual(len(self.controller.operations), 32)

    def test_operation_header_validation_and_bounds(self):
        for operation in ("", "0123456789abcdef", "0123456789abcde.1", "0123456789abcdef0.1",
                          "0123456789abcdeg.1", "0123456789abcdeF.1", "0123456789abcdef.0",
                          "0123456789abcdef.01", "0123456789abcdef.-1", "0123456789abcdef.+1",
                          "0123456789abcdef.1000000000", "0123456789abcdef.1x",
                          "0123456789abcdef.1,0123456789abcdef.2", "0123456789abcdef.1.2",
                          ["0123456789abcdef.1"] * 2):
            with self.subTest(operation=operation):
                self.assertEqual(self.post("/api/settings", {}, operation)[0], 400)
                self.assertEqual(self.controller.operations, {})
        for number in (1, 999999999):
            self.assertEqual(self.post("/api/settings", {}, "0123456789abcdef." + str(number))[0], 200)

    def test_rejected_controller_requests_record_their_operation(self):
        for path, invalid, valid in (("/api/settings", dict(round=7), dict(round=8)),
                                      ("/api/start", dict(extra=1), {}),
                                      ("/api/stop", dict(look="none"), dict(look="off")),
                                      ("/api/stop", dict(look="off", extra=1), dict(look="off"))):
            with self.subTest(path=path, invalid=invalid):
                self.controller.operations.clear()
                self.assertEqual(self.post(path, invalid, "0123456789abcdef.2")[0], 400)
                self.assertEqual(self.post(path, valid, "0123456789abcdef.1")[0], 409)
        for path, value in (("/api/start", {}), ("/api/stop", dict(look="off"))):
            self.controller.operations.clear()
            self.assertEqual(self.post(path, value, "0123456789abcdef.2")[0], 503)
            self.controller.connection(True)
            self.assertEqual(self.post(path, value, "0123456789abcdef.1")[0], 409)
            self.controller.connection(False)
        self.assertFalse(self.controller.running)
        self.assertEqual(self.controller.settings, f.DEFAULTS)
        self.assertEqual(self.client.sent, [])

    def test_start_blocked_before_controller_cannot_overtake_a_newer_stop(self):
        self.controller.connection(True)
        arrived, release = threading.Event(), threading.Event()
        start = self.controller.start
        def delayed(*args):
            arrived.set()
            if not release.wait(2):
                raise RuntimeError("test release timeout")
            return start(*args)
        responses = []
        with mock.patch.object(self.controller, "start", side_effect=delayed):
            thread = threading.Thread(target=lambda: responses.append(
                self.post("/api/start", {}, "0123456789abcdef.1")))
            thread.start()
            try:
                self.assertTrue(arrived.wait(1))
                self.assertEqual(self.post("/api/stop", dict(look="off"), "0123456789abcdef.2")[0], 200)
            finally:
                release.set()
                thread.join(timeout=1)
        self.assertFalse(thread.is_alive())
        self.assertEqual(responses[0][0], 409)
        self.assertFalse(self.controller.running)
        self.assertEqual(self.client.sent, [])
        self.controller.tick()
        self.assertEqual([entry[2] for entry in self.client.sent], [f.LOOKS["off"]] * 2)

    def test_status_page_and_real_script_csp_hash(self):
        code, headers, body = self.request(path="/")
        self.assertEqual((code, body), (200, FIXTURE))
        digest = base64.b64encode(hashlib.sha256(b"void 0;").digest()).decode()
        expected = ("default-src 'none'; script-src 'sha256-" + digest + "' 'self'; style-src 'unsafe-inline'; "
                    "img-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        self.assertEqual(headers["Content-Security-Policy"], expected)
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        code, headers, body = self.request()
        self.assertEqual(code, 200)
        self.assertEqual(set(json.loads(body)), {"running", "started_at", "ends_at", "server_time", "last_end", "settings", "now", "lamps", "mqtt", "programs", "contract_version", "library_revision", "library_pending", "hidden_programs", "favourites", "chosen", "lights"})
        page = ROOT / "service/farbspiel-page.html"
        if page.exists():
            import re
            raw, csp = f.load_page(page)
            script = re.findall(rb"<script\b[^>]*>(.*?)</script\b[^>]*>", raw, re.S | re.I)[0]
            self.assertIn(base64.b64encode(hashlib.sha256(script).digest()).decode(), csp)
            self.assertIn("' 'self'; style-src", csp)

    def test_scene_bytes_headers_and_exact_conditional_get(self):
        etag = '"' + hashlib.sha256(SCENE).hexdigest() + '"'
        code, headers, body = self.request(path="/scene.js")
        self.assertEqual((code, body), (200, SCENE))
        expected = {"Content-Type": "text/javascript; charset=utf-8", "Content-Length": str(len(SCENE)),
                    "Cache-Control": "no-cache", "ETag": etag, "X-Content-Type-Options": "nosniff",
                    "Cross-Origin-Resource-Policy": "same-origin",
                    "Content-Security-Policy": "default-src 'none'"}
        for name, value in expected.items():
            self.assertEqual(headers[name], value, name)
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        conditional = [("Host", "localhost:8766"), ("If-None-Match", etag)]
        code, headers, body = self.request(path="/scene.js", headers=conditional)
        self.assertEqual((code, body), (304, b""))
        self.assertEqual(self.wire_response.partition(b"\r\n\r\n")[2], b"")
        self.assertNotIn("Content-Length", headers)
        for name, value in expected.items():
            if name != "Content-Length":
                self.assertEqual(headers[name], value, name)
        for matches in ((etag, etag), ('W/' + etag,), ('*',), ('"other"',), (etag + ', "other"',)):
            with self.subTest(matches=matches):
                headers = [("Host", "localhost:8766")] + [("If-None-Match", match) for match in matches]
                self.assertEqual(self.request(path="/scene.js", headers=headers)[::2], (200, SCENE))

    def test_response_write_failures_never_send_a_second_response_or_log_exception(self):
        self.controller.connection(True)
        for method, path, conditional in (("GET", "/scene.js", False), ("GET", "/scene.js", True),
                                          ("GET", "/", False), ("GET", "/api/status", False),
                                          ("GET", "/missing", False), ("POST", "/api/start", False)):
            for error in (TimeoutError, BrokenPipeError, ConnectionResetError, OSError):
                for fail_headers in (False, True):
                    if conditional and not fail_headers:
                        continue  # A 304 has no body write.
                    with self.subTest(method=method, path=path, cached=conditional, error=error, headers=fail_headers):
                        headers = [("Host", "localhost:8766")]
                        if conditional:
                            headers.append(("If-None-Match", self.server.scene_etag))
                        if method == "POST":
                            self.controller.stop("off")
                            self.assertFalse(self.controller.running)
                            headers += [("X-Farbspiel", "1"), ("Content-Type", "application/json"),
                                        ("Content-Length", "2")]
                        writes = []
                        def send(data, output):
                            writes.append(data)
                            if fail_headers or len(writes) == 2:
                                output.write(data[:max(1, len(data) // 2)])
                                raise error("sensitive-fixture")
                            output.write(data)
                        # The intentionally truncated wire body cannot be parsed
                        # by HTTPResponse; inspect the actual writes instead.
                        with contextlib.redirect_stderr(io.StringIO()) as logs:
                            try:
                                self.request(method, path, b"{}" if method == "POST" else b"", headers, send=send)
                            except (http.client.HTTPException, ValueError):
                                pass
                        self.assertEqual(len(writes), 1 if fail_headers else 2)
                        self.assertEqual(b"".join(writes).count(b"HTTP/1.0 "), 1)
                        if method == "POST":
                            self.assertTrue(self.controller.running)
                            self.assertTrue(writes[0].startswith(b"HTTP/1.0 200 "))
                        self.assertNotIn(b"sensitive-fixture", b"".join(writes))
                        self.assertEqual(logs.getvalue(), "")

    def test_scene_chunks_share_one_deadline_including_headers(self):
        self.server.scene = b"x" * (8 * 64 * 1024 + 17)
        timeouts, writes = [], []
        def send(data, output):
            writes.append(data)
            output.write(data)
            self.clock.advance(6)  # Simulate progress that would reset an idle timeout.
        with mock.patch.object(f.time, "monotonic", self.clock.monotonic):
            with self.assertRaises(http.client.IncompleteRead):
                self.request(path="/scene.js", send=send, settimeout=timeouts.append)
        self.assertEqual(timeouts, [5, 30, 24, 18, 12, 6])
        self.assertEqual(self.clock.now, 30)
        self.assertEqual([len(data) for data in writes[1:]], [64 * 1024] * 4)
        self.assertEqual(b"".join(writes).count(b"HTTP/1.0 "), 1)

    def test_large_scene_is_complete_when_within_deadline(self):
        body = self.server.scene = b"x" * (8 * 64 * 1024 + 17)
        writes = []
        def send(data, output):
            writes.append(data)
            output.write(data)
        self.assertEqual(self.request(path="/scene.js", send=send)[::2], (200, body))
        self.assertEqual([len(data) for data in writes[1:]], [64 * 1024] * 8 + [17])

    def test_scene_deadline_stops_writer_while_peer_keeps_reading_single_bytes(self):
        # Local IPC exercises the real socket sendall without a loopback bind.
        client, writer = socket.socketpair()
        self.server.scene = b"x" * (1024 * 1024)
        writer.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        client.settimeout(1)
        thread = threading.Thread(target=f.Handler, args=(writer, ("127.0.0.1", 12345), self.server),
                                  daemon=True)
        received = bytearray()
        try:
            client.sendall(b"GET /scene.js HTTP/1.1\r\nHost: localhost:8766\r\n\r\n")
            with mock.patch.object(f.Handler, "scene_write_timeout", .15), \
                    contextlib.redirect_stderr(io.StringIO()) as logs:
                thread.start()
                for _ in range(100):
                    received.extend(client.recv(1))
                    if not thread.is_alive():
                        break
                    threading.Event().wait(.005)
                thread.join(timeout=.5)
                self.assertFalse(thread.is_alive(), "trickling peer left a writer thread behind")
                # The handler doesn't own socket close when called directly.
                writer.shutdown(socket.SHUT_WR)
                while data := client.recv(64 * 1024):
                    received.extend(data)
            self.assertEqual(logs.getvalue(), "")
            self.assertEqual(received.count(b"HTTP/1.0 "), 1)
            self.assertIn(b"HTTP/1.0 200", received)
            self.assertLess(len(received), len(self.server.scene))
        finally:
            client.close()
            writer.close()
            thread.join(timeout=1)

    def test_scene_missing_is_404_even_with_conditional_get(self):
        self.server.scene, self.server.scene_etag = None, None
        for headers in (None, [("Host", "localhost:8766"), ("If-None-Match", '*')]):
            self.assertEqual(self.request(path="/scene.js", headers=headers)[0], 404)
        self.assertEqual(self.request(path="/")[0], 200)
        self.assertEqual(self.request()[0], 200)
        self.controller.connection(True)
        self.assertEqual(self.post("/api/start", {})[0], 200)

    def test_scene_path_security_guards_and_methods(self):
        for peer in ("127.0.0.1", "192.0.2.99", "198.51.100.3"):
            self.assertEqual(self.request(path="/scene.js", peer=peer)[0], 200)
        for peer in ("203.0.113.9", "203.0.113.1", "::ffff:192.0.2.2"):
            self.assertEqual(self.request(path="/scene.js", peer=peer)[0], 403)
        invalid = [[], [("Host", "evil.invalid")], [("Host", "localhost:80")],
                   [("Host", "localhost:8766"), ("Host", "localhost:8766")]]
        for name, value in (("Origin", "null"), ("Origin", "http://evil.invalid"),
                            ("Origin", "http://127.0.0.1:8766"), ("Sec-Fetch-Site", "same-site"),
                            ("Sec-Fetch-Site", "cross-site")):
            invalid.append([("Host", "localhost:8766"), (name, value)])
        for name, value in (("Origin", "http://localhost:8766"), ("Sec-Fetch-Site", "same-origin")):
            invalid.append([("Host", "localhost:8766"), (name, value), (name, value)])
        for headers in invalid:
            with self.subTest(headers=headers):
                self.assertEqual(self.request(path="/scene.js", headers=headers)[0], 403)
        for host in f.ALLOWED_HOSTS:
            headers = [("Host", host), ("Origin", "http://" + host), ("Sec-Fetch-Site", "same-origin")]
            self.assertEqual(self.request(path="/scene.js", headers=headers)[0], 200)
        for path in ("/scene.js?", "/scene.js?x=1", "/scene.js#fragment"):
            self.assertEqual(self.request(path=path)[0], 400)
        for path in ("/scene.js/", "/scene%2ejs", "/Scene.js"):
            self.assertEqual(self.request(path=path)[0], 404)
        for method in ("POST", "OPTIONS", "HEAD", "PUT"):
            self.assertEqual(self.request(method, "/scene.js", b"{}")[0],
                             self.request(method, "/unknown", b"{}")[0])
        self.assertEqual(self.request("HEAD", "/scene.js")[0], 501)

    def test_scene_file_limits_unreadable_and_missing_fixed_log(self):
        path = self.root / "scene.js"
        for body in (SCENE, SCENE.ljust(4 * 1024 * 1024, b' ')):
            path.write_bytes(body)
            with contextlib.redirect_stderr(io.StringIO()) as logs:
                self.assertEqual(f.load_scene(path), (body, '"' + hashlib.sha256(body).hexdigest() + '"'))
            self.assertEqual(logs.getvalue(), "")
        for body in (b'', SCENE.ljust(4 * 1024 * 1024 + 1, b' ')):
            path.write_bytes(body)
            with contextlib.redirect_stderr(io.StringIO()) as logs:
                self.assertEqual(f.load_scene(path), (None, None))
            self.assertEqual(logs.getvalue(), "farbspiel: scene unavailable; /scene.js returns 404\n")
        for error in (FileNotFoundError("sensitive-fixture"), PermissionError("sensitive-fixture")):
            with mock.patch.object(Path, "open", side_effect=error), contextlib.redirect_stderr(io.StringIO()) as logs:
                self.assertEqual(f.load_scene(path), (None, None))
            self.assertEqual(logs.getvalue(), "farbspiel: scene unavailable; /scene.js returns 404\n")

    def test_scene_path_validation_before_any_read(self):
        name = "a" * 32 + "-farbspiel-scene.js"
        for path in ("", "/tmp/" + name, "/nix/store/../" + name, "/nix/store/x/../" + name,
                     "/nix/store/x/" + name, "/nix/store//" + name, "/nix/store/a-farbspiel-scene.js",
                     "/nix/store/" + "a" * 32 + "-farbspiel-page.html", "/nix/store/" + name + "/"):
            with self.subTest(path=path), mock.patch.dict(os.environ, FARBSPIEL_SCENE_FILE=path), \
                    mock.patch.object(Path, "open") as read:
                with self.assertRaises(ValueError):
                    f.load_scene()
                read.assert_not_called()
        configured = "/nix/store/" + name
        with mock.patch.dict(os.environ, FARBSPIEL_SCENE_FILE=configured), \
                mock.patch.object(Path, "open", autospec=True,
                                  return_value=contextlib.nullcontext(io.BytesIO(SCENE))) as read:
            self.assertEqual(f.load_scene()[0], SCENE)
        read.assert_called_once_with(Path(configured), "rb")

    def test_allowed_and_refused_peers(self):
        for peer in ("127.0.0.1", "::1", "192.0.2.99", "198.51.100.3"):
            self.assertTrue(f.allowed_peer(peer))
        for peer in ("203.0.113.9", "203.0.113.1", "203.0.113.11", "invalid", "::ffff:192.0.2.2"):
            self.assertFalse(f.allowed_peer(peer))
        with mock.patch.object(f, "allowed_peer", return_value=False):
            self.assertEqual(self.request()[0], 403)

    def test_host_origin_fetch_checks_and_duplicates(self):
        invalid = [[], [("Host", "evil.invalid")], [("Host", "localhost:80")],
                   [("Host", "localhost:8766"), ("Host", "localhost:8766")]]
        for key, value in (("Origin", "http://evil.invalid"), ("Origin", "null"),
                           ("Origin", "http://127.0.0.1:8766"), ("Sec-Fetch-Site", "same-site"),
                           ("Sec-Fetch-Site", "cross-site")):
            invalid.append([("Host", "localhost:8766"), (key, value)])
        for key, value in (("Origin", "http://localhost:8766"), ("Sec-Fetch-Site", "same-origin")):
            invalid.append([("Host", "localhost:8766"), (key, value), (key, value)])
        for headers in invalid:
            with self.subTest(headers=headers):
                self.assertEqual(self.request(headers=headers)[0], 403)
        for host in f.ALLOWED_HOSTS:
            self.assertEqual(self.request(headers=[("Host", host), ("Origin", "http://" + host), ("Sec-Fetch-Site", "same-origin")])[0], 200)

    def test_post_headers_type_length_and_duplicates(self):
        good = [("Host", "localhost:8766"), ("X-Farbspiel", "1"),
                ("Content-Type", "application/json"), ("Content-Length", "2")]
        for key in ("X-Farbspiel", "Content-Type", "Content-Length"):
            missing = [(k, v) for k, v in good if k != key]
            duplicate = good + [(k, v) for k, v in good if k == key]
            for headers in (missing, duplicate):
                self.assertEqual(self.request("POST", "/api/start", b"{}", headers)[0], 403 if key == "X-Farbspiel" else 400)
        for key, value in (("X-Farbspiel", "0"), ("Content-Type", "text/plain"),
                           ("Content-Type", "application/json; charset=utf-8"),
                           ("Content-Length", "-1"), ("Content-Length", "1025"),
                           ("Content-Length", "nan"), ("Content-Length", "+2")):
            headers = [(k, value if k == key else v) for k, v in good]
            self.assertEqual(self.request("POST", "/api/start", b"{}", headers)[0], 403 if key == "X-Farbspiel" else 400)
        self.assertEqual(self.request("POST", "/api/start", b"{}", good + [("Transfer-Encoding", "chunked")])[0], 400)

    def test_post_validation_query_method_routes_and_disconnected(self):
        for method in ("PUT", "DELETE", "PATCH", "HEAD", "TRACE"):
            self.assertEqual(self.request(method)[0], 501)
        self.assertEqual(self.request("OPTIONS")[0], 403)
        self.assertEqual(self.request(path="/missing")[0], 404)
        self.assertEqual(self.request(path="/api/status?")[0], 400)
        self.assertEqual(self.request("POST", "/api/start?x=1")[0], 400)
        for path, body in (("/api/start", b'{"extra":1}'), ("/api/settings", b'{"round":true}'),
                           ("/api/settings", b'{"round":NaN}'), ("/api/stop", b'{"look":"none"}'),
                           ("/api/stop", b'{}'), ("/api/start", b'[]'), ("/api/start", b'{broken'),
                           ("/api/settings", b'{"x":1}'), ("/api/stop", b'{"look":[]}'),
                           ("/api/settings", b'')):
            self.assertEqual(self.request("POST", path, body)[0], 400)
        for path, body in (("/api/start", b"{}"), ("/api/stop", b'{"look":"off"}')):
            code, headers, raw = self.request("POST", path, body)
            self.assertEqual((code, json.loads(raw)), (503, dict(error="mqtt_disconnected")))

    def test_post_success_and_internal_redaction(self):
        self.controller.connection(True)
        for path, body in (("/api/settings", b'{"program":"sea","duration":0}'),
                           ("/api/start", b""), ("/api/stop", b'{"look":"warm"}')):
            self.assertEqual(self.request("POST", path, body)[0], 200)
        self.assertEqual(self.request("POST", "/api/settings", b"{}" + b" " * 1022)[0], 200)
        with mock.patch.object(self.controller, "status", side_effect=RuntimeError("sensitive-fixture")):
            with contextlib.redirect_stderr(io.StringIO()) as logs:
                code, headers, raw = self.request()
            self.assertEqual((code, raw), (500, b'{"error": "internal"}'))
            self.assertEqual(logs.getvalue(), "farbspiel: HTTP request failed\n")

    def test_page_path_validation_before_any_read(self):
        for path in ("/tmp/page.html", "/nix/store/../page.html", "/nix/store/a-page.html",
                     "/nix/store/" + "a" * 32 + "-other.html", "/nix/store/x/../" + "a" * 32 + "-farbspiel-page.html"):
            with mock.patch.dict(os.environ, FARBSPIEL_PAGE_FILE=path), mock.patch.object(Path, "read_bytes") as read:
                with self.assertRaises(ValueError):
                    f.load_page()
                read.assert_not_called()
        for page in (b"<title>none</title>", b"<script></script><script></script>", b'<script src="x"></script>'):
            with mock.patch.object(Path, "read_bytes", return_value=page):
                with self.assertRaises(ValueError):
                    f.load_page(self.root / "fixture")

    def test_csp_hash_accepts_script_end_tag_attributes_and_whitespace(self):
        script = b"void 0;"
        digest = base64.b64encode(hashlib.sha256(script).digest()).decode()
        for ending in (b"</script\t\n bar>", b"</SCRIPT ignored>"):
            page = b"<script>" + script + ending
            with mock.patch.object(Path, "read_bytes", return_value=page):
                self.assertIn("script-src 'sha256-" + digest + "' 'self';", f.load_page(self.root / "fixture")[1])
        configured = "/nix/store/" + "a" * 32 + "-farbspiel-page.html"
        with mock.patch.dict(os.environ, FARBSPIEL_PAGE_FILE=configured), \
                mock.patch.object(Path, "read_bytes", autospec=True, return_value=FIXTURE) as read:
            self.assertEqual(f.load_page()[0], FIXTURE)
        read.assert_called_once_with(Path(configured))

    def test_freebind_and_fixed_server_error_log(self):
        server = object.__new__(f.Server)
        server.socket = mock.Mock()
        with mock.patch.object(f.sys, "platform", "linux"), mock.patch.object(f.ThreadingHTTPServer, "server_bind"):
            server.server_bind()
        server.socket.setsockopt.assert_called_once_with(socket.IPPROTO_IP, getattr(socket, "IP_FREEBIND", 15), 1)
        with contextlib.redirect_stderr(io.StringIO()) as logs:
            f.Server.handle_error(server, None, ("sensitive-fixture", 0))
        self.assertEqual(logs.getvalue(), "farbspiel: HTTP request failed\n")

    def test_all_program_log_calls_are_literals_and_errors_never_echo_input(self):
        import ast
        tree = ast.parse((ROOT / "service/farbspiel.py").read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "log":
                self.assertIsInstance(node.args[0], ast.Constant)
                self.assertIsInstance(node.args[0].value, str)
        for path, body in (("/sensitive-fixture", b"{}"),
                           ("/api/settings", b'{"sensitive-fixture": "sensitive-fixture"}')):
            with contextlib.redirect_stderr(io.StringIO()) as logs:
                code, headers, raw = self.request("POST", path, body)
            self.assertNotIn(b"sensitive-fixture", raw)
            self.assertNotIn("sensitive-fixture", logs.getvalue())
        with mock.patch.object(f, "serve", side_effect=RuntimeError("sensitive-fixture")):
            with contextlib.redirect_stderr(io.StringIO()) as logs:
                self.assertEqual(f.main(), 1)
        self.assertEqual(logs.getvalue(), "farbspiel: startup failed; check service configuration\n")

    def serve_fixture(self, scene, overrides=None):
        callbacks = {}
        stop, client, controller = mock.Mock(), mock.Mock(), mock.Mock()
        stop.wait.side_effect = lambda: callbacks[f.signal.SIGTERM](f.signal.SIGTERM, None)
        configuration = dict(CREDENTIALS_DIRECTORY="/ignored/fixture", FARBSPIEL_PORT="8766",
                             FARBSPIEL_LISTEN_ADDRESSES=",".join(f.ADDRESSES))
        configuration.update(overrides or {})
        options = f.runtime_options(configuration)
        servers = [mock.MagicMock() for _ in options["addresses"]]
        for server in servers:
            server.__enter__.return_value = server
        with mock.patch.dict(os.environ, configuration, clear=True), \
                mock.patch.multiple(f, TOPICS=f.TOPICS, ALLOWED_HOSTS=f.ALLOWED_HOSTS, NETWORKS=f.NETWORKS), \
                mock.patch.object(f, "load_page", return_value=(FIXTURE, "fixture-csp")), \
                mock.patch.object(f, "load_scene", return_value=scene) as load_scene, \
                mock.patch.object(Path, "read_text", autospec=True,
                                  return_value="MQTT_USER=fixture\nMQTT_PASS=fixture") as read, \
                mock.patch.object(f, "MQTT", return_value=SimpleNamespace(client=client, controller=controller)) as mqtt, \
                mock.patch.object(f, "Controller") as make_controller, \
                mock.patch.object(f, "Server", side_effect=servers) as constructor, \
                mock.patch.object(f.threading, "Thread") as thread, \
                mock.patch.object(f.threading, "Event", return_value=stop), \
                mock.patch.object(f.signal, "signal", side_effect=lambda sig, handler: callbacks.update({sig: handler})), \
                contextlib.redirect_stderr(io.StringIO()) as logs:
            f.serve()
            self.assertEqual((f.TOPICS, f.ALLOWED_HOSTS, f.NETWORKS),
                             (options["topics"], options["hosts"], options["networks"]))
            self.assertEqual(mqtt.call_args.args[0], (options["mqtt_host"] or "127.0.0.1", "fixture", "fixture"))
            self.assertEqual(mqtt.call_args.kwargs, {"port": options["mqtt_port"]})
            mqtt.call_args.args[1](client)
            make_controller.assert_called_once_with(client, options["state_dir"], devices=options["devices"])
        read.assert_called_once_with(options["credentials_file"])
        load_scene.assert_called_once_with()
        self.assertIn(f.signal.SIGTERM, callbacks)
        stop.set.assert_called_once()
        self.assertEqual(constructor.call_args_list, [mock.call((address, options["port"]), f.Handler)
                                                     for address in options["addresses"]])
        self.assertEqual(thread.call_args_list, [mock.call(target=server.serve_forever, daemon=True)
                                                 for server in servers])
        controller.shutdown.assert_called_once()
        controller.thread.join.assert_called_once_with(timeout=3)
        client.disconnect.assert_called_once()
        client.loop_stop.assert_called_once()
        for server in servers:
            server.shutdown.assert_called_once()
            self.assertEqual((server.scene, server.scene_etag), scene)
        self.assertEqual(logs.getvalue(), "farbspiel: UI/API listening\n")

    def test_sigterm_routes_to_shutdown_and_closes_all_listeners(self):
        self.serve_fixture((None, None))

    def test_scene_loaded_once_and_shared_by_all_listeners(self):
        self.serve_fixture((SCENE, '"' + hashlib.sha256(SCENE).hexdigest() + '"'))

    def test_serve_uses_explicit_deployment_configuration(self):
        self.serve_fixture((None, None), {
            "FARBSPIEL_LISTEN_ADDRESSES": "127.0.0.1,192.0.2.10", "FARBSPIEL_PORT": "9876",
            "FARBSPIEL_ALLOWED_HOSTS": "lights.example.invalid",
            "FARBSPIEL_ALLOWED_NETWORKS": "127.0.0.0/8,192.0.2.0/24",
            "FARBSPIEL_MQTT_HOST": "broker.example.invalid", "FARBSPIEL_MQTT_PORT": "1884",
            "FARBSPIEL_TOPIC_UP": "z2m/example/light/upper", "FARBSPIEL_TOPIC_DOWN": "z2m/example/light/lower",
            "FARBSPIEL_STATE_DIRECTORY": "/tmp/controller-state",
            "FARBSPIEL_MQTT_CREDENTIALS_FILE": "/tmp/controller-credentials"})

    def test_real_loopback_http_when_permitted(self):
        try:
            server = f.Server(("127.0.0.1", 0), f.Handler)
        except PermissionError:
            if os.environ.get("FARBSPIEL_REQUIRE_LOOPBACK") == "1" or os.environ.get("CI") == "true":
                raise
            self.skipTest("loopback bind refused by sandbox; in-memory HTTP checks still run")
        server.page, server.csp, server.controller = self.page, self.csp, self.controller
        server.scene = SCENE + b" " * (1024 * 1024)
        server.scene_etag = '"' + hashlib.sha256(server.scene).hexdigest() + '"'
        thread = threading.Thread(target=server.serve_forever, kwargs=dict(poll_interval=.01), daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection(*server.server_address, timeout=3)
            conn.request("GET", "/api/status", headers={"Host": "localhost:8766"})
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.read())["mqtt"], "disconnected")
            conn.close()
            conn = http.client.HTTPConnection(*server.server_address, timeout=3)
            conn.request("GET", "/scene.js", headers={"Host": "localhost:8766"})
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Content-Security-Policy"), "default-src 'none'")
            self.assertEqual(response.getheader("ETag"), server.scene_etag)
            self.assertEqual(response.read(), server.scene)
            conn.close()
            conn = http.client.HTTPConnection(*server.server_address, timeout=3)
            conn.request("GET", "/scene.js", headers={"Host": "localhost:8766",
                                                      "If-None-Match": server.scene_etag})
            response = conn.getresponse()
            self.assertEqual(response.status, 304)
            self.assertEqual(response.getheader("ETag"), server.scene_etag)
            self.assertEqual(response.read(), b"")
            conn.close()
            with socket.create_connection(server.server_address, timeout=3) as aborted:
                aborted.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                aborted.sendall(b"GET /scene.js HTTP/1.1\r\nHost: localhost:8766\r\n\r\n")
                self.assertIn(b"HTTP/1.0 200", aborted.recv(512))
            conn = http.client.HTTPConnection(*server.server_address, timeout=3)
            conn.request("GET", "/api/status", headers={"Host": "localhost:8766"})
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.read())["mqtt"], "disconnected")
            conn.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == "__main__":
    unittest.main()
