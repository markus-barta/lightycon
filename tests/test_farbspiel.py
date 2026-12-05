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


class LegacyPayloadTests(unittest.TestCase):
    def test_rounding_at_hue_wrap_sends_zero_in_payload_and_snapshot(self):
        # These phases previously rounded to 360.0; the contract requires < 360.
        for program, phase in (("rainbow", .8749), ("sunset", .0747)):
            with self.subTest(program=program), tempfile.TemporaryDirectory() as directory:
                settings = dict(f.DEFAULTS, program=program, round=8, offset=0)
                payloads = f.step_payloads(settings, phase)
                self.assertEqual([p["color"]["hue"] for p in payloads.values()], [0.0, 0.0])
                clock = Clock()
                client = Client(clock)
                controller = f.Controller(client, directory, clock)
                controller.connection(True)
                controller.configure(settings)
                controller.phase = phase
                controller.start()
                controller.tick()
                for lamp in f.TOPICS:
                    self.assertEqual(controller.status()["now"]["sent"][lamp], f.hs(0.0))

    def test_payload_bytes_captured_before_catalogue_refactor(self):
        # Captured from the unmodified service at 96825eb43 (567 pairs per id).
        expected = {'rainbow': '95aa5c5bcb0d18ea14521b56ffffc7d1dcdec6f505211218e8f1d02360d9e73c', 'sunset': '00efb64e39691802e31ff802589194565e9dca1a2ad7f60e0a1f111eb75dee25', 'sea': 'd5bf3585bb4ebb1c674e3ac217db1854897309e54ac3dc1edb2e15f18e9c0632', 'party': '1d58578bb1e42b43b5a6adf30fe09ce724ab1654f9a3a7e6725c5784fb7a6741'}
        for program, digest in expected.items():
            with self.subTest(program=program):
                payloads = [f.step_payloads(dict(f.DEFAULTS, program=program, round=seconds,
                                               offset=offset, brightness=bri), phase)
                            for seconds, offset, bri, phase in itertools.product(
                                (8, 48, 300), (0, 90, 180), (5, 80, 100),
                                (0, .125, 1/6, .25, .5, .75, .99))]
                self.assertEqual(hashlib.sha256(json.dumps(payloads).encode()).hexdigest(), digest)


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
            self.assertEqual(set(p), {"id", "names", "group", "kind", "colours", "tempo", "bri", "season"})
            self.assertEqual(set(p["names"]), {"en", "de"})
            for name in p["names"].values():
                self.assertIsInstance(name, str)
                self.assertTrue(1 <= len(name) <= 32)
                self.assertFalse(any(ord(c) < 32 or ord(c) == 127 for c in name))
            self.assertNotIn("hues", p)
            self.assertTrue(f.valid_settings({"program": p["id"]}))
        for pid in ("", "unknown", "RAINBOW", None, 1, [], {}):
            self.assertFalse(f.valid_settings({"program": pid}))
        self.assertEqual(f.PROGRAM_BY_ID["rainbow"]["colours"], [{"hue": 0, "sat": 100}, {"hue": 360, "sat": 100}])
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
            "tempo": (None, 7, 301, 8.0, True), "bri": (4, 101, 5.0, True),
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
        for value in (None, {}, [], [base] * 65, [base, base], [dict(base, extra=1)],
                      [base, f.PROGRAM_BY_ID["relax"]]):
            self.assertFalse(f.valid_programs(value))
        for kind in ("swing", "steps"):
            for length in (1, 9):
                self.assertFalse(f.valid_programs([dict(base, kind=kind, colours=[f.hs(0)] * length)]))
            for length in (2, 8):
                self.assertTrue(f.valid_programs([dict(base, kind=kind, colours=[f.hs(0)] * length)]))
        mixed = [f.hs(0), {"ct": 200}]
        self.assertFalse(f.valid_programs([dict(base, kind="swing", colours=mixed)]))
        self.assertTrue(f.valid_programs([dict(base, kind="steps", colours=mixed)]))
        self.assertTrue(f.valid_programs([dict(base, kind="still", tempo=None, colours=mixed)]))
        self.assertFalse(f.valid_programs([dict(base, kind="still")]))
        self.assertTrue(f.valid_programs([dict(base, tempo=8, bri=5, season={"from": "2026-01-01", "to": "2026-04-03"})]))
        self.assertTrue(f.valid_programs([dict(base, tempo=300, bri=100)]))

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
        expected = {
            "krampus": ((f.hs(0), f.hs(345)), (f.hs(18), f.hs(355))),
            "nikolaus": ((f.hs(0, 95), f.hs(42, 80)), (f.hs(42, 80), {"ct": 370})),
            "advent": ((f.hs(27, 85-5/12), f.hs(37, 80+5/12)), (f.hs(28, 85-5/6), f.hs(36, 80+5/6))),
            "christmas": ((f.hs(0, 95), f.hs(130, 90)), (f.hs(130, 90), f.hs(44, 80))),
            "silent-night": (({"ct": 455}, f.hs(40, 70)),),
            "new-year": ((f.hs(45, 90), f.hs(310)), ({"ct": 153}, f.hs(230))),
            "winter": ((f.hs(187.5, 35+10/12), f.hs(212.5, 45-10/12)), (f.hs(190, 35+10/6), f.hs(210, 45-10/6))),
            "carnival": ((f.hs(0), f.hs(175)), (f.hs(30), f.hs(210))),
            "valentine": ((f.hs(332.5, 85+5/12), f.hs(357.5, 90-5/12)), (f.hs(335, 85+5/6), f.hs(355, 90-5/6))),
            "easter": ((f.hs(55, 45), f.hs(280, 35)), (f.hs(150, 40), f.hs(330, 40))),
            "halloween": ((f.hs(25), f.hs(95, 90)), (f.hs(95, 90), f.hs(275))),
            "austria": ((f.hs(0), {"ct": 200}), ({"ct": 200}, f.hs(0))),
            "birthday": ((f.hs(330, 80), f.hs(175, 80)), (f.hs(50, 90), f.hs(270, 80))),
            "relax": (({"ct": 370}, {"ct": 370}),),
            "read": (({"ct": 250}, {"ct": 250}),),
            "concentrate": (({"ct": 200}, {"ct": 200}),),
            "energize": (({"ct": 153}, {"ct": 153}),),
            "nightlight": (({"ct": 500}, f.hs(30, 90)),),
            "dinner": (({"ct": 415}, f.hs(32, 60)),),
            "cosy": ((f.hs(23.3, 75-5/12), f.hs(36.7, 70+5/12)), (f.hs(24.7, 75-5/6), f.hs(35.3, 70+5/6))),
            "romance": ((f.hs(340, 70), f.hs(285, 90)),),
            "movie": (({"ct": 500}, f.hs(230, 90)),),
            "northern-lights": ((f.hs(137.5, 90-10/6), f.hs(270.8, 80)), (f.hs(145, 90-10/3), f.hs(251.7, 80))),
            "forest": ((f.hs(90.4, 70+5/12), f.hs(144.6, 75-5/12)), (f.hs(95.8, 70+5/6), f.hs(139.2, 75-5/6))),
            "dawn": ((f.hs(13.3, 60-5/12), f.hs(46.7, 55+5/12)), (f.hs(16.7, 60-5/6), f.hs(43.3, 55+5/6))),
            "fireplace": ((f.hs(18), f.hs(12)), (f.hs(28), f.hs(35, 95))),
            "sea": ((f.hs(168.8), f.hs(256.2)), (f.hs(177.5), f.hs(247.5))),
            "sunset": ((f.hs(336.2), f.hs(38.8)), (f.hs(342.5), f.hs(32.5))),
            "rainbow": ((f.hs(15), f.hs(195)), (f.hs(30), f.hs(210))),
            "party": ((f.hs(0), f.hs(190)), (f.hs(35), f.hs(280))),
            "disco": ((f.hs(0), f.hs(60)), (f.hs(120), f.hs(180))),
        }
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
                        clock.advance(controller.status()["now"]["interval"])
                    controller.tick()
                    self.assertEqual(len(client.sent), (index + 1) * 2)
                    snapshot = controller.status()["now"]["sent"]
                    self.assertEqual(set(snapshot), {"up", "down", "program", "round", "brightness", "offset"})
                    for lamp, want, (_, topic, payload) in zip(f.TOPICS, pair, client.sent[-2:]):
                        self.assertEqual(topic, f.TOPICS[lamp] + "/set")
                        self.assertEqual(payload["state"], "ON")
                        self.assertEqual(payload["brightness"], 94)
                        self.assertEqual(payload["transition"], .3 if scene["kind"] in ("steps", "still") else 1.0)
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
                settings = dict(f.DEFAULTS, program="nightlight", round=seconds, offset=offset)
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
                                     dict(up={"ct": 415}, down=f.hs(32, 60), program="dinner",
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
        self.assertEqual(snapshot, dict(up={"ct": 500}, down=f.hs(30, 90), **changes))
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
        self.assertEqual(snapshot, dict(up={"ct": 250}, down={"ct": 250}, program="read",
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
        snapshot = dict(up={"ct": 415}, down=f.hs(32, 60), program="dinner",
                        round=48, brightness=20, offset=0)
        self.assertEqual(self.c.status()["settings"]["brightness"], 20)
        self.assertEqual([p["brightness"] for p in self.payloads()], [178, 178, 51, 51])
        self.assertEqual(self.c.status()["now"]["sent"], snapshot)
        self.advance(60)
        self.assertEqual(len(self.client.sent), 4)
        self.assertEqual(self.c.status()["now"]["sent"], snapshot)
        self.assertIsNone(self.c._wait_timeout())

    def test_swing_ct_multiple_stops_and_ring_unwrapped_hues(self):
        scene = dict(f.PROGRAM_BY_ID["sea"], id="fixture", colours=[{"ct": 153}, {"ct": 300}, {"ct": 500}])
        with mock.patch.dict(f.PROGRAM_BY_ID, fixture=scene):
            self.assertTrue(f.valid_programs([scene]))
            for phase, expected in ((0, 153), (.125, 226), (.25, 300), (.375, 400), (.5, 500), (.75, 300), (1, 153)):
                self.assertEqual(f.colour("fixture", phase), {"ct": expected})
            payload = f.step_payloads(dict(f.DEFAULTS, program="fixture", round=24, offset=180), 0)
            self.assertEqual(payload["up"]["color_temp"], 178)
            self.assertEqual(payload["down"]["color_temp"], 467)
            scene.update(kind="ring", colours=[f.hs(350, 50), f.hs(710, 100)])
            self.assertEqual(f.colour("fixture", .5), f.hs(170, 75))
            scene.update(colours=[f.hs(0), f.hs(360)])
            self.assertEqual(f.colour("fixture", .99999), f.hs(0))
            scene.update(kind="steps", colours=[f.hs(720, 45), {"ct": 200}])
            self.assertEqual(f.colour("fixture", 0), f.hs(0, 45))

    def test_steps_offsets_for_three_four_and_eight_stops(self):
        for pid, lower in (("nikolaus", (f.hs(0, 95), f.hs(0, 95), f.hs(42, 80))),
                           ("krampus", (f.hs(0), f.hs(18), f.hs(345))),
                           ("carnival", (f.hs(0), f.hs(55), f.hs(175)))):
            for offset, want in zip((0, 90, 180), lower):
                payload = f.step_payloads(dict(f.DEFAULTS, program=pid, offset=offset), 0)["down"]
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
                settings = dict(f.DEFAULTS, program=program, round=seconds)
                self.assertEqual(f.interval(settings), max(1, seconds / 6) if program == "party" else expected)
        for percent, expected in ((5, 13), (80, 203), (100, 254)):
            self.assertEqual(f.step_payloads(dict(f.DEFAULTS, brightness=percent), 0)["up"]["brightness"], expected)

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
        # Round 24 gives one second/one twenty-fourth forward for smooth fades.
        for program in ("rainbow", "sunset", "sea", "party"):
            for offset in (0, 90, 180):
                for phase in (0, .125, .25, .5, .75, .99):
                    settings = dict(f.DEFAULTS, program=program, offset=offset, round=24)
                    payloads = f.step_payloads(settings, phase)
                    for lamp in ("up", "down"):
                        target = phase + (0 if program == "party" else 1 / 24)
                        if lamp == "down":
                            target += offset / 360
                        if program == "party":
                            slot = math.floor(phase * 6)
                            shift = {0: 0, 90: 1, 180: 3}[offset] if lamp == "down" else 0
                            expected = (0, 35, 120, 190, 280, 320)[(slot + shift) % 6]
                        else:
                            expected = f.colour(program, target)["hue"]
                        self.assertEqual(payloads[lamp]["color"]["hue"], expected)
                        self.assertEqual(payloads[lamp]["color"]["saturation"], 100)
                        self.assertEqual(payloads[lamp]["transition"], .3 if program == "party" else 1)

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
            self.assertEqual(self.c.status()["last_end"]["look"], look)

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
        with mock.patch.object(f.tempfile, "mkstemp", side_effect=OSError("sensitive-exception")):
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
            self.assertAlmostEqual(self.c.next_step, (math.floor(when / 8) + 1) * 8)

    def test_party_settings_wait_for_near_boundary(self):
        self.c.configure(dict(program="party", round=12))
        self.play()
        self.clock.advance(1.7)
        self.c.configure(dict(offset=180))
        self.c.tick()
        self.assertEqual(self.client.sent, [])
        self.advance(.3)  # Settings ride the boundary at 2, without delay.
        self.assertEqual(len(self.client.sent), 2)
        self.advance(.71)
        self.assertEqual(len(self.client.sent), 2)
        self.assertEqual([p["color"]["hue"] for p in self.payloads()[-2:]], [35, 280])
        self.assertAlmostEqual(self.c.next_step, 4)

    def test_party_exact_boundaries_do_not_repeat_slots_from_roundoff(self):
        for period in (8, 12, 48, 300):
            self.c.configure(dict(program="party", round=period, duration=0))
            self.c.start()
            start = self.clock.now
            for index in range(120):
                self.clock.now = start + index * period / 6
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
        expected.update(program="rainbow", round=48, brightness=80, offset=0)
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
        expected.update(changes)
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

        def payloads(settings, phase):
            nonlocal computed
            self.assertTrue(lock.locked())
            result = compute(settings, phase)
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
        self.assertEqual(self.c.status()["settings"], dict(f.DEFAULTS, **changes))
        self.assertEqual([p["color"]["hue"] for p in self.payloads()], [30.0, 30.0])
        self.assertEqual([p["brightness"] for p in self.payloads()], [203, 203])
        self.assertEqual(self.c.status()["now"]["sent"],
                         dict(up=f.hs(30.0), down=f.hs(30.0), program="rainbow", round=48, brightness=80, offset=0))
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
                         dict(up=f.hs(30.0), down=f.hs(30.0), program="rainbow", round=48, brightness=80, offset=0))
        self.advance(1)
        self.assertEqual(self.c.status()["now"]["sent"], dict(up=f.hs(0), down=f.hs(190), **changes))
        self.assertEqual([p["color"]["hue"] for p in self.payloads()[-2:]], [0, 190])
        self.assertEqual([p["brightness"] for p in self.payloads()[-2:]], [94, 94])

    def test_failed_step_handoffs_preserve_the_previous_sent_snapshot(self):
        for prior in (False, True):
            for fail_at in (1, 2):
                for failure in ("rc", "exception"):
                    with self.subTest(prior=prior, fail_at=fail_at, failure=failure):
                        self.clock.advance(4)
                        self.c.configure(f.DEFAULTS.copy())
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
                    self.c.configure(f.DEFAULTS.copy())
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
        self.assertAlmostEqual(self.c.next_step, 8)
        self.advance(7)
        self.assertEqual([p["color"]["hue"] for p in self.payloads()[-2:]], [35, 120])

    def test_party_round_eight_boundaries_survive_rapid_settings_changes(self):
        self.c.configure(dict(program="party", round=8, duration=0))
        self.c.start()
        self.c.tick()
        hues = (0, 35, 120, 190, 280, 320)
        with mock.patch.object(self.c, "_save"):
            for slot in range(1, 25):
                previous = (slot - 1) * 8 / 6
                boundary = slot * 8 / 6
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
                                 dict(up=f.hs(hues[slot % 6]), down=f.hs(hues[(slot + 3) % 6]),
                                      program="party", round=8, brightness=5 + 99 % 96, offset=180))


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
        self.assertEqual(set(json.loads(body)), {"running", "started_at", "ends_at", "server_time", "last_end", "settings", "now", "lamps", "mqtt", "programs"})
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
            make_controller.assert_called_once_with(client, options["state_dir"])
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
