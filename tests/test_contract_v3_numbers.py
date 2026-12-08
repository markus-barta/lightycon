"""OPS-975: contract numeric types on real encoded runtime answers, fakes only."""

from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_EVEN
import json
import re
import socket
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from service import api_v3, farbspiel, v3_runtime as v3
from service.adapters import pendant
from service.adapters.home_assistant import HABudget
from service.adapters.nanoleaf import ControllerLane
from fakes.ha_fake import FakeHA
from fakes.nanoleaf_fake import NanoleafFake
from fakes.wled_fake import WledFake
from test_adapter_pendant import Fixture
from test_v3_runtime import Clock, Files, light
from test_v3_runtime_http import memory_request


class RawNumber(str):
    """Keep the original JSON lexeme, including exponent and trailing digits."""


@dataclass(frozen=True)
class Number:
    low: str
    high: str
    places: int = 4
    integer: bool = False
    open_low: bool = False
    open_high: bool = False


def integer(low, high):
    return Number(str(low), str(high), integer=True)


# Field-to-type map, derived from docs/contract-v3.md (line numbers below).
# This is a numeric walker, not a second full object/enum/nullable validator.
# No key-name heuristic: every numeric path must have an explicit type here.
VERSION = integer(3, 3)                         # L9: integer discriminator
REVISION = integer(0, 9007199254740991)         # L21
TIME = Number("0", "253402300799.9999")         # L22: nearest-even <=4 places
PHASE = Number("0", "1", open_high=True)       # L23: floor, never round to 1
SECONDS = Number("0", "3600", open_low=True)   # L24: PositiveSeconds
PENDANT_SECONDS = Number("1", "3600")          # L24, L89: pendant minimum 1
COLOUR = {"hue": Number("0", "720"), "sat": Number("0", "100"),
          "ct": integer(153, 500)}             # L31: authored Colour
STOP = dict(COLOUR, position=Number("0", "1")) # L31: Stop position includes 1
RECIPE = {"colours": [STOP], "tempo": integer(2, 3600), "bri": integer(1, 100),
          "transition": integer(0, 100)}       # L31, L301, L309-312
SETTINGS = {"round": integer(2, 3600), "brightness": integer(1, 100),
            "offset": integer(0, 359), "duration": integer(0, 1440),
            "transition": integer(0, 100)}     # L31, L89: SettingsV2
FAVOURITES = [{"colour": COLOUR}]              # L31: six Favourite objects
LAST_END = {"at": TIME}                       # L89
OTHER_SENT = {"at": TIME, **{k: SETTINGS[k] for k in
              ("brightness", "round", "offset", "transition")}}  # L98-104
# L11 explicitly inherits pendant output rounding (v2 L232-234): hue one
# decimal, mixed saturation SIX decimals. Do not grant that exception to
# authored colours or non-pendant frame samples (v3 L263).
PENDANT_SAMPLE = {"hue": Number("0", "360", places=1, open_high=True),
                  "sat": Number("0", "100", places=6), "ct": integer(153, 500)}
PENDANT_SENT = {"up": PENDANT_SAMPLE, "down": PENDANT_SAMPLE,
                **{k: SETTINGS[k] for k in ("brightness", "round", "offset", "transition")}}
FRAME_SAMPLE = {"hue": Number("0", "360", places=1, open_high=True),
                "sat": Number("0", "100"), "ct": integer(153, 500)}  # L263
PLAYBACK = {"started_at": TIME, "ends_at": TIME, "last_end": LAST_END,
            "settings": SETTINGS, "favourites": FAVOURITES,
            "now": {"phase": PHASE, "interval": SECONDS, "sent": OTHER_SENT}}  # L91-105
PENDANT_PLAYBACK = dict(PLAYBACK, now={"phase": PHASE, "interval": PENDANT_SECONDS,
                                     "sent": PENDANT_SENT})  # L89
SUMMARY = {"observed_at": TIME}               # L77-85
LIGHT = {"connection": {"checked_at": TIME}, "layout": SUMMARY,
         "effects": dict(SUMMARY, count=integer(0, 512)), "playback": PLAYBACK}  # L62-85
STATUS = {"contract_version": VERSION, "library_revision": REVISION,
          "server_time": TIME, "programs": [RECIPE], "hidden_programs": [RECIPE],
          "lights": [lambda value: dict(LIGHT, playback=PENDANT_PLAYBACK)
                     if value["kind"] == "pendant" else LIGHT], **PENDANT_PLAYBACK}  # L44-61
HOUSE = {"contract_version": VERSION, "library_revision": REVISION,
         "run_library_revision": REVISION, "started_at": TIME}  # L411-419

# L170-181: normalized Path coordinates, nearest-even position modulo 1.
UNIT = Number("0", "1")
POSITIVE_NUMBER = Number("0.0001", "65535")    # L25
ANGLE = Number("0", "360", open_high=True)    # L181
COORDINATE = Number("-65535", "65535")         # L25
RESOURCE = integer(0, 65535)                   # L19
PATH = {"aspect": POSITIVE_NUMBER, "points": [{"x": UNIT, "y": UNIT,
        "position": PHASE, "device": {"x": UNIT, "y": UNIT}}]}
# L188-220: closed geometry union; integer indexes never get decimal rules.
GEOMETRY = {
    "pendant": {},
    "hue-area": {"elements": [{"id": RESOURCE}], "channels": [{
        "id": integer(0, 255), "element": RESOURCE, "x": COORDINATE,
        "y": COORDINATE, "z": COORDINATE,
        "members": [{"service": RESOURCE, "index": RESOURCE, "light": RESOURCE}]}],
        "segments": [{"service": RESOURCE, "index": RESOURCE,
                      "start": RESOURCE, "length": integer(1, 65535)}]},
    "nanoleaf": {"global_orientation": ANGLE, "panels": [{
        "id": RESOURCE, "x": COORDINATE, "y": COORDINATE,
        "orientation": ANGLE, "side_length": POSITIVE_NUMBER}]},
    "lametric-sky": {"pixel": {"width": integer(1, 4096), "height": integer(1, 4096)},
        "triangle": {"width": integer(1, 4096), "height": integer(1, 4096)},
        "tiles": [{"id": RESOURCE, "x": COORDINATE, "y": COORDINATE,
                   "orientation": ANGLE, "side_length": POSITIVE_NUMBER}]},
    "wled": {"led_count": integer(1, 65535), "matrix": {
        "width": integer(1, 4096), "height": integer(1, 4096), "map": [integer(-1, 65534)]},
        "segments": [{"id": integer(0, 255), "start": integer(0, 65534),
            "stop": integer(1, 65535), "start_y": integer(0, 4095),
            "stop_y": integer(1, 4096), "grouping": integer(1, 65535),
            "spacing": RESOURCE, "offset": RESOURCE}]},
}
LAYOUT = {"contract_version": VERSION, "layout": {"observed_at": TIME,
          "geometry": lambda value: GEOMETRY[value["type"]], "path": PATH}}  # L159-175
EFFECTS = {"contract_version": VERSION, "effects": {"observed_at": TIME}}  # L269-278
FRAME = {"contract_version": VERSION, "frame": {"sent": OTHER_SENT,
         "samples": [{"colour": FRAME_SAMPLE}]}}  # L263
TARGETS = {"contract_version": VERSION, "library_revision": REVISION,
           "targets": lambda value: {key: RECIPE for key in value}}  # L303-315


def raw_json(body):
    def invalid_constant(token):
        raise AssertionError("nonfinite JSON number: " + token)
    return json.loads(body, parse_int=RawNumber, parse_float=RawNumber,
                      parse_constant=invalid_constant)


def walk_numbers(value, schema, path="$", found=None):
    """Walk every original number token; never re-encode or round a value."""
    found = {} if found is None else found
    if callable(schema) and isinstance(value, dict):
        schema = schema(value)
    if isinstance(value, RawNumber):
        assert isinstance(schema, Number), f"{path}: unmapped number {value}"
        pattern = r"-?(0|[1-9][0-9]*)"
        if not schema.integer:
            pattern += r"(\.[0-9]{1," + str(schema.places) + r"})?"
        assert re.fullmatch(pattern, value), f"{path}: invalid number lexeme {value} ({schema})"
        number, low, high = Decimal(value), Decimal(schema.low), Decimal(schema.high)
        assert (number > low if schema.open_low else number >= low), f"{path}: below bound: {value}"
        assert (number < high if schema.open_high else number <= high), f"{path}: above bound: {value}"
        found[path] = value
    elif isinstance(value, dict):
        for key, item in value.items():
            walk_numbers(item, schema.get(key) if isinstance(schema, dict) else None,
                         path + "." + key, found)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            walk_numbers(item, schema[0] if isinstance(schema, list) else None,
                         f"{path}[{index}]", found)
    return found


class NumericWalkerTests(unittest.TestCase):
    def test_rejects_bad_raw_lexemes_bounds_and_unmapped_numbers(self):
        for body, schema in (
                (b"3.0", VERSION), (b"3e0", VERSION), (b"1e-4", PHASE),
                (b"0.1234000", PHASE), (b"1", PHASE), (b"-0.1", PHASE),
                (b"0", SECONDS), (b"3600.0001", SECONDS), (b"0.9999", PENDANT_SECONDS),
                (b"253402300800", TIME), (b"0.123456", FRAME_SAMPLE["sat"]),
                (b"{\"new\":0}", {}), (b"NaN", TIME)):
            with self.subTest(body=body), self.assertRaises(AssertionError):
                walk_numbers(raw_json(body), schema)
        walk_numbers(raw_json(b'{"hue":359.9,"sat":12.345678,"ct":153}'), PENDANT_SAMPLE)
        # Numeric-looking identifiers/strings must not become number tokens.
        self.assertEqual(walk_numbers(raw_json(b'{"name":"1e20","flag":true}'), {}), {})


class RuntimeNumberConformance(unittest.TestCase):
    def setUp(self):
        self.files, self.clock = Files(), Clock()
        self.addCleanup(self.files.close)
        self.counter = 0
        mqtt_fixture = Fixture(self, clock=self.clock, recovery_profile=False)
        recovery = self.files.root / "pendant-recovery.json"
        recovery.write_text("{}")
        recovery.chmod(0o600)
        self.canvas, self.wled = NanoleafFake(self.clock, irregular=True), WledFake(clock=self.clock)
        self.ha = FakeHA(("light.reference",))
        nano_authority, ha_authority = self.files.root / "nano-authority", self.files.root / "ha-authority"
        nano_authority.write_bytes(self.canvas.load())
        ha_authority.write_bytes(b"synthetic-ha-authority")
        nano_authority.chmod(0o600)
        ha_authority.chmod(0o600)
        rows = [light(), light("canvas", "nanoleaf", index=2), light("strip", "wled", index=3),
                light("via-ha", "wled", route="ha", index=4)]
        rows[0].update(credential_file=str(mqtt_fixture.authority), options=dict(
            pendant_topics=list(mqtt_fixture.binding.topics), pendant_recovery_file=str(recovery)))
        rows[1].update(credential_file=str(nano_authority), options=dict(
            panels=[11, 12, 19], verified_canvas=True, orientation_confirmed=True))
        rows[3].update(credential_file=str(ha_authority), ha=dict(
            entities=["light.reference"], reviewed=True, profile="nanoleaf", user="reference_user"))
        self.files.value = dict(lights=rows)

        wled = self.wled
        class Binding:
            recovery_profile = None
            last_attempt = None
            def __init__(self, *args, **kwargs):
                pass
            def __call__(self, *args, **kwargs):
                return wled.request(*args, **kwargs)

        # All runtime adapters remain real. Only their I/O and waits are faked.
        # Forbid an accidental network escape, even to a loopback listener.
        self.enterContext(patch.object(socket.socket, "connect", side_effect=AssertionError("real socket connect")))
        with patch("service.adapters.wled_io.WledHttpBinding", Binding), \
                patch("service.adapters.nanoleaf.SocketHTTPTransport", return_value=self.canvas), \
                patch("service.adapters.nanoleaf.ControllerLane", side_effect=lambda clock, wait: ControllerLane(clock, clock.advance)), \
                patch("service.adapters.home_assistant.HAHTTPTransport", return_value=self.ha), \
                patch("service.adapters.home_assistant.HABudget", side_effect=lambda **kw: HABudget(**kw, wait=self.clock.advance)):
            self.runtime = v3.Runtime(self.files.config(), producer=farbspiel, clock=self.clock)
        self.addCleanup(self.runtime.close)
        self.runtime.registry.get("strip").adapter.transport._wait = self.clock.advance
        adapter = self.runtime.registry.get("pendant").adapter
        self.assertIs(type(adapter), pendant.PendantAdapter)
        class Marker:
            @property
            def value(inner):
                return json.loads(recovery.read_text())
        self.mqtt = mqtt_fixture.mqtt
        self.mqtt.store = Marker()
        adapter._mqtt_module = self.mqtt
        self.server = SimpleNamespace(v3_runtime=self.runtime)
        # Run deterministic scheduler work, including real cache/health/event
        # maintenance. Do not start a wall-clock scheduler thread.
        for _ in range(25):
            self.tick()
            self.clock.advance(1.01234567)
        for lid in self.runtime.scheduler.ids:
            self.assertEqual(self.runtime.registry.get(lid).adapter.truth().state, "ready", lid)
        # Walk nonempty hidden_programs as well as the visible catalogue.
        self.request("POST", "/api/scenes/hide", id="sunset")

    def tick(self):
        for lid in self.runtime.scheduler.ids:
            self.runtime.scheduler.work(lid)
        self.assertEqual(self.runtime.scheduler.errors, 0)

    def request(self, method, path, **value):
        self.counter += 1
        raw = memory_request(farbspiel, self.server, method, path,
                             dict(contract_version=3, **value) if method == "POST" else None,
                             operation=self.counter)
        head, body = raw.split(b"\r\n\r\n", 1)
        code = int(head.split()[1])
        self.assertEqual(code, 200, (path, code, body))
        return body

    def start_house(self, *, transition=0, wrapped_hue=False):
        # Mixed CT/HS interpolation forces the pendant's six-place saturation
        # exception; irregular Canvas positions force non-round boundary delays.
        scene = dict(name="Fractional", kind="moving", colours=[
            dict(ct=333, position=0), dict(hue=237.1234, sat=63.2345, position=.3719),
            dict(hue=411.4321 if wrapped_hue else 311.4321, sat=63.2345, position=.8237)], tempo=37, bri=73,
            transition=transition, plays="loop", direction="reverse")
        recipe = {key: deepcopy(scene[key]) for key in api_v3.RECIPE_KEYS}
        self.request("POST", "/api/scenes/override", id="rainbow", scene=scene)
        targets = {lid: dict(source="self") if lid == "pendant" else dict(source="colours", **recipe)
                   for lid in self.runtime.scheduler.ids}
        self.request("POST", "/api/scenes/targets", id="rainbow", targets=targets)
        for lid in self.runtime.scheduler.ids:
            self.request("POST", "/api/lights/participation", light=lid, enabled=True)
            self.request("POST", "/api/settings", light=lid, program="rainbow", round=37,
                         brightness=73, offset=117, duration=7, transition=transition, direction="reverse")
        action = json.loads(self.request("POST", "/api/house/start", program="rainbow"))
        self.assertTrue(all(result["outcome"] == "accepted" for result in action["results"]), action)
        # Honor the pendant's one-second animation floor across replacement
        # house runs, while keeping both wall time and phase fractional.
        self.clock.advance(1.123456789)
        self.tick()
        return recipe

    def all_gets(self):
        # v3 L357-362 and api_v3.DETAIL: every GET family, every light and
        # every visible/hidden scene. A newly added detail surface fails here.
        self.assertEqual(api_v3.DETAIL.pattern,
            r"/api/(?:lights/([a-z0-9-]{1,24})/(layout|effects|frame)|scenes/([a-z0-9-]{1,24})/(targets))\Z")
        status_body = self.request("GET", "/api/status")
        yield "/api/status", status_body, STATUS
        yield "/api/house/status", self.request("GET", "/api/house/status"), HOUSE
        status = json.loads(status_body)
        for entry in status["lights"]:
            self.assertIs(type(entry["capabilities"]["brightness"]), bool)
            for surface, schema in (("layout", LAYOUT), ("effects", EFFECTS), ("frame", FRAME)):
                path = f'/api/lights/{entry["id"]}/{surface}'
                if surface == "frame" and entry["kind"] == "pendant":
                    # L263 explicitly refuses pendant frames; exercise the
                    # actual error encoder too (fixed body contains no numbers).
                    raw = memory_request(farbspiel, self.server, "GET", path)
                    head, body = raw.split(b"\r\n\r\n", 1)
                    self.assertEqual(int(head.split()[1]), 400)
                    self.assertEqual(json.loads(body), {"error": "unsupported"})
                else:
                    body = self.request("GET", path)
                yield path, body, schema
        for scene in status["programs"] + status["hidden_programs"]:
            path = f'/api/scenes/{scene["id"]}/targets'
            yield path, self.request("GET", path), TARGETS

    def test_running_runtime_every_get_number_conforms_on_raw_json(self):
        snapshots = 0
        pendant_precisions = []
        for transition in (0, 43):
            self.start_house(transition=transition)
            for _ in range(4):
                answers = {}
                for path, body, schema in self.all_gets():
                    with self.subTest(transition=transition, snapshot=snapshots, path=path):
                        numbers = walk_numbers(raw_json(body), schema)
                        self.assertTrue(numbers or path == "/api/lights/pendant/frame")
                        if path == "/api/status":
                            pendant_precisions.extend(Decimal(token).as_tuple().exponent for key, token in
                                numbers.items() if key in ("$.now.sent.up.sat", "$.now.sent.down.sat"))
                        answers[path] = json.loads(body)
                status, house = answers["/api/status"], answers["/api/house/status"]
                self.assertTrue(house["running"])
                self.assertEqual({m["light"] for m in house["members"] if m["state"] == "running"},
                                 set(self.runtime.scheduler.ids))
                for entry in status["lights"]:
                    playback = entry["playback"]
                    self.assertTrue(playback["running"], entry["id"])
                    self.assertIsNotNone(playback["now"]["sent"], entry["id"])
                    self.assertIsNotNone(playback["now"]["interval"], entry["id"])
                    self.assertGreater(playback["now"]["phase"], 0)
                    if entry["kind"] != "pendant":
                        frame = answers[f'/api/lights/{entry["id"]}/frame']["frame"]
                        self.assertTrue(frame["samples"])
                        self.assertEqual(frame["sent"], playback["now"]["sent"])
                        self.assertEqual(frame["sent"]["route"], entry["mode"])
                snapshots += 1
                self.clock.advance(1.357913579)
                self.tick()
        self.assertIn(-6, pendant_precisions, "exercise the explicit pendant saturation exception")
        self.request("POST", "/api/house/stop", look="off")
        for path, body, schema in self.all_gets():
            with self.subTest(stopped=path):
                walk_numbers(raw_json(body), schema)
        self.assertTrue(self.mqtt.clients[-1].calls)
        self.assertTrue(self.canvas.commands)
        self.assertTrue(self.wled.pixels)
        self.assertTrue(self.ha.calls)
        self.assertEqual(self.wled.violations, [])
        self.assertEqual(self.ha.violations, 0)

    def test_encoded_interval_rounds_but_scheduler_keeps_unrounded_delay(self):
        self.start_house(transition=43)
        # Fading scenes use round/24 here. This independent expected value is
        # deliberately nonrepresentable at four places; no source inspection.
        for lid in ("canvas", "strip", "via-ha"):
            with self.subTest(light=lid):
                expected = 37 / 24
                # The initial batch came through Scheduler.work. Exercise the
                # engine directly at the deadline so refresh I/O cannot move
                # the manual clock past the boundary under examination.
                self.runtime.next_frame[lid] = 0
                self.runtime.paint(lid)
                due = self.runtime.next_frame[lid]
                raw_delay = due - self.clock().mono
                self.assertAlmostEqual(raw_delay, expected, places=12)
                rounded = Decimal(str(expected)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_EVEN)
                self.assertNotEqual(Decimal(str(expected)), rounded, "fixture must expose precision loss")
                status = raw_json(self.request("GET", "/api/status"))
                playback = next(e["playback"] for e in status["lights"] if e["id"] == lid)
                token = playback["now"]["interval"]
                self.assertEqual(Decimal(token), rounded)
                walk_numbers(token, SECONDS)
                self.assertNotAlmostEqual(raw_delay, float(token), places=10)
                sent = deepcopy(self.runtime.api.playbacks[lid]["now"]["sent"])
                self.clock.now = due - .00000001
                self.runtime.paint(lid)
                self.assertEqual(self.runtime.api.playbacks[lid]["now"]["sent"], sent)
                self.clock.now = due
                if lid == "strip":
                    self.runtime.paint(lid)
                    self.assertGreater(self.runtime.next_frame[lid], due)
                    self.assertAlmostEqual(self.runtime.next_frame[lid] - self.clock().mono, expected, places=12)

    def test_wrapped_hue_samples_conform_without_rejecting_wled_output(self):
        # 411.4 % 360 produces 51.39999999999998 without final normalization.
        self.start_house(wrapped_hue=True)
        status = json.loads(self.request("GET", "/api/status"))
        for entry in status["lights"]:
            self.assertTrue(entry["playback"]["running"], entry["id"])
            if entry["kind"] != "pendant":
                body = self.request("GET", f'/api/lights/{entry["id"]}/frame')
                walk_numbers(raw_json(body), FRAME)
        frame = json.loads(self.request("GET", "/api/lights/strip/frame"))["frame"]
        self.assertIn(51.4, [s["colour"].get("hue") for s in frame["samples"]])


if __name__ == "__main__":
    unittest.main()
