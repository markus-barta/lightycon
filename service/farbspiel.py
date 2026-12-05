#!/usr/bin/env python3
"""LAN colour controller. No device discovery, automatic start, or shell parsing."""

import base64
import colorsys
import hashlib
import ipaddress
import json
import math
import os
import re
import shlex
import signal
import socket
import stat
import sys
import tempfile
import threading
import time
from contextlib import ExitStack
from copy import deepcopy
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

DEFAULTS = dict(light="pendant", program="rainbow", round=48, brightness=80, offset=0,
                duration=120, end="default", transition=100, plays="loop", direction="forward")
LEGACY_FIELDS = frozenset(("program", "round", "brightness", "offset", "duration", "end"))
SENT_FIELDS = ("program", "round", "brightness", "offset", "transition", "plays", "direction")
STATUS_LIMIT = 128 * 1024
FAVOURITES = [dict(id=str(i), name=name, colour=value) for i, (name, value) in enumerate((
    ("Daylight", {"ct": 165}), ("Cool", {"ct": 220}), ("Neutral", {"ct": 270}),
    ("Warm", {"ct": 370}), ("Candle", {"ct": 455}), ("Amber", {"hue": 30, "sat": 70})), 1)]


def hs(hue, sat=100):
    return dict(hue=hue, sat=sat)


# Ordered public catalogue; dates are resolved per request in Europe/Vienna.
PROGRAMS = [
    dict(id="krampus", names=dict(en="Krampus", de="Krampus"), group="season", kind="steps", colours=[hs(0), hs(18), hs(345), hs(355)], tempo=16, bri=70, season=None),
    dict(id="nikolaus", names=dict(en="Nikolaus", de="Nikolaus"), group="season", kind="steps", colours=[hs(0, 95), hs(42, 80), {"ct": 370}], tempo=60, bri=80, season=None),
    dict(id="advent", names=dict(en="Advent", de="Advent"), group="season", kind="swing", colours=[hs(26, 85), hs(38, 80)], tempo=120, bri=60, season=None),
    dict(id="christmas", names=dict(en="Christmas", de="Weihnachten"), group="season", kind="steps", colours=[hs(0, 95), hs(130, 90), hs(44, 80)], tempo=90, bri=75, season=None),
    dict(id="silent-night", names=dict(en="Silent night", de="Stille Nacht"), group="season", kind="still", colours=[{"ct": 455}, hs(40, 70)], tempo=None, bri=45, season=None),
    dict(id="new-year", names=dict(en="New Year's Eve", de="Silvester"), group="season", kind="steps", colours=[hs(45, 90), {"ct": 153}, hs(310), hs(230)], tempo=12, bri=100, season=None),
    dict(id="winter", names=dict(en="Winter", de="Winter"), group="season", kind="swing", colours=[hs(185, 35), hs(215, 45)], tempo=150, bri=70, season=None),
    dict(id="carnival", names=dict(en="Carnival", de="Fasching"), group="season", kind="steps", colours=[hs(h) for h in (0, 30, 55, 120, 175, 210, 270, 320)], tempo=10, bri=100, season=None),
    dict(id="valentine", names=dict(en="Valentine's", de="Valentinstag"), group="season", kind="swing", colours=[hs(330, 85), hs(360, 90)], tempo=90, bri=60, season=None),
    dict(id="easter", names=dict(en="Easter", de="Ostern"), group="season", kind="steps", colours=[hs(55, 45), hs(150, 40), hs(280, 35), hs(330, 40)], tempo=90, bri=80, season=None),
    dict(id="halloween", names=dict(en="Halloween", de="Halloween"), group="season", kind="steps", colours=[hs(25), hs(95, 90), hs(275)], tempo=30, bri=70, season=None),
    dict(id="austria", names=dict(en="Austria", de="Nationalfeiertag"), group="season", kind="steps", colours=[hs(0), {"ct": 200}, hs(0)], tempo=60, bri=80, season=None),
    dict(id="birthday", names=dict(en="Birthday", de="Geburtstag"), group="season", kind="steps", colours=[hs(330, 80), hs(50, 90), hs(175, 80), hs(270, 80)], tempo=24, bri=90, season=None),
    dict(id="relax", names=dict(en="Relax", de="Entspannen"), group="mood", kind="still", colours=[{"ct": 370}, {"ct": 370}], tempo=None, bri=60, season=None),
    dict(id="read", names=dict(en="Read", de="Lesen"), group="mood", kind="still", colours=[{"ct": 250}, {"ct": 250}], tempo=None, bri=85, season=None),
    dict(id="concentrate", names=dict(en="Concentrate", de="Konzentrieren"), group="mood", kind="still", colours=[{"ct": 200}, {"ct": 200}], tempo=None, bri=100, season=None),
    dict(id="energize", names=dict(en="Energize", de="Energie"), group="mood", kind="still", colours=[{"ct": 153}, {"ct": 153}], tempo=None, bri=100, season=None),
    dict(id="nightlight", names=dict(en="Nightlight", de="Nachtlicht"), group="mood", kind="still", colours=[{"ct": 500}, hs(30, 90)], tempo=None, bri=10, season=None),
    dict(id="dinner", names=dict(en="Dinner", de="Abendessen"), group="mood", kind="still", colours=[{"ct": 415}, hs(32, 60)], tempo=None, bri=70, season=None),
    dict(id="cosy", names=dict(en="Cosy", de="Gemütlich"), group="mood", kind="swing", colours=[hs(22, 75), hs(38, 70)], tempo=180, bri=50, season=None),
    dict(id="romance", names=dict(en="Romance", de="Romantik"), group="mood", kind="still", colours=[hs(340, 70), hs(285, 90)], tempo=None, bri=40, season=None),
    dict(id="movie", names=dict(en="Movie night", de="Kinoabend"), group="mood", kind="still", colours=[{"ct": 500}, hs(230, 90)], tempo=None, bri=20, season=None),
    dict(id="northern-lights", names=dict(en="Northern lights", de="Nordlicht"), group="nature", kind="swing", colours=[hs(130, 90), hs(175, 80), hs(290, 80)], tempo=120, bri=70, season=None),
    dict(id="forest", names=dict(en="Forest", de="Wald"), group="nature", kind="swing", colours=[hs(85, 70), hs(150, 75)], tempo=120, bri=70, season=None),
    dict(id="dawn", names=dict(en="Dawn", de="Morgenrot"), group="nature", kind="swing", colours=[hs(10, 60), hs(50, 55)], tempo=150, bri=60, season=None),
    dict(id="fireplace", names=dict(en="Fireplace", de="Kaminfeuer"), group="nature", kind="steps", colours=[hs(18), hs(28), hs(12), hs(35, 95)], tempo=8, bri=60, season=None),
    dict(id="sea", names=dict(en="Sea", de="Meer"), group="nature", kind="swing", colours=[hs(160), hs(265)], tempo=48, bri=80, season=None),
    dict(id="sunset", names=dict(en="Sunset", de="Sonnenuntergang"), group="nature", kind="swing", colours=[hs(330), hs(405)], tempo=48, bri=80, season=None),
    dict(id="rainbow", names=dict(en="Rainbow", de="Regenbogen"), group="colour", kind="ring", colours=[hs(0), hs(360)], tempo=48, bri=80, season=None),
    dict(id="party", names=dict(en="Party", de="Party"), group="colour", kind="steps", colours=[hs(h) for h in (0, 35, 120, 190, 280, 320)], tempo=60, bri=100, season=None),
    dict(id="disco", names=dict(en="Disco", de="Disco"), group="colour", kind="steps", colours=[hs(h) for h in (0, 120, 240, 60, 180, 300)], tempo=9, bri=100, season=None),
]
# Data migration only: every moving recipe runs through the same engine below.
for _program in PROGRAMS:
    _kind = _program["kind"]
    _program.update(transition=0 if _kind in ("steps", "still") else 100,
                    plays="pingpong" if _kind == "swing" else "loop",
                    direction="forward", edited=False, targets={"pendant": {"source": "self"}})
    if _kind != "still":
        if _kind == "ring":
            _program["colours"] = [hs(h) for h in (0, 90, 180, 270)]
        _count = len(_program["colours"])
        _program["colours"] = [dict(c, position=round(k / (_count - 1 if _kind == "swing" else _count), 4))
                               for k, c in enumerate(_program["colours"])]
        _program["kind"] = "moving"
del _program, _kind, _count
PROGRAM_BY_ID = {program["id"]: program for program in PROGRAMS}
SEASONS = {
    "krampus": ((12, 5), (12, 5)), "nikolaus": ((12, 6), (12, 6)),
    "advent": ((12, 1), (12, 23)), "christmas": ((12, 24), (12, 26)),
    "silent-night": ((12, 24), (12, 26)), "new-year": ((12, 31), (1, 1)),
    "winter": ((12, 1), (2, 28)), "valentine": ((2, 14), (2, 14)),
    "halloween": ((10, 31), (10, 31)), "austria": ((10, 26), (10, 26)),
}


def easter(year):
    """Gregorian Easter Sunday (Meeus/Jones/Butcher)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    value = h + l - 7 * m + 114
    return date(year, value // 31, value % 31 + 1)


def season_occurrence(program, today):
    if program not in SEASONS and program not in ("easter", "carnival"):
        return None
    for year in range(today.year - 1, today.year + 2):
        if program == "easter":
            start, end = easter(year) - timedelta(days=2), easter(year) + timedelta(days=1)
        elif program == "carnival":
            ash = easter(year) - timedelta(days=46)
            start, end = ash - timedelta(days=7), ash - timedelta(days=1)
        else:
            first, last = SEASONS[program]
            start = date(year, *first)
            end = date(year + (last < first), *last)
        if today <= end:
            return {"from": start.isoformat(), "to": end.isoformat()}


def catalogue(timestamp):
    today = datetime.fromtimestamp(timestamp, ZoneInfo("Europe/Vienna")).date()
    return [dict(deepcopy(program), season=season_occurrence(program["id"], today))
            for program in PROGRAMS]


def valid_name(value, maximum=32):
    return (isinstance(value, str) and 1 <= len(value) <= maximum
            and not all(c.isspace() or c == "\u0085" for c in value)
            and not any(ord(c) < 32 or 127 <= ord(c) <= 159 or 0xd800 <= ord(c) <= 0xdfff
                        or c in "\u061c\u200e\u200f\u2028\u2029\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069" for c in value))


def decimal_number(value, maximum):
    return (type(value) in (int, float) and math.isfinite(value) and 0 <= value <= maximum
            and value == round(value, 4) and "e" not in str(value).lower())


def valid_colour(value):
    if not isinstance(value, dict):
        return False
    if value.keys() == {"ct"}:
        return type(value["ct"]) is int and 153 <= value["ct"] <= 500
    return (value.keys() == {"hue", "sat"}
            and all(decimal_number(value[k], limit) for k, limit in (("hue", 720), ("sat", 100))))


def valid_programs(programs):
    if not isinstance(programs, list) or len(programs) > 63:
        return False
    ids, previous = set(), -1
    for program in programs:
        if not isinstance(program, dict) or program.keys() != {"id", "names", "group", "kind", "colours", "tempo", "bri", "season", "transition", "plays", "direction", "edited", "targets"}:
            return False
        pid, names, group, kind = (program[k] for k in ("id", "names", "group", "kind"))
        if not isinstance(pid, str) or not re.fullmatch(r"[a-z0-9-]{1,24}", pid) or pid in ids:
            return False
        ids.add(pid)
        if not isinstance(names, dict) or names.keys() != {"en", "de"}:
            return False
        if any(not valid_name(name) for name in names.values()):
            return False
        if group not in ("season", "mood", "nature", "colour", "mine") or kind not in ("moving", "still"):
            return False
        if (group == "mine") != bool(re.fullmatch(r"mine-[0-9a-f]{16}", pid)):
            return False
        if (type(program["edited"]) is not bool or (group == "mine" and program["edited"])
                or program["targets"] != {"pendant": {"source": "self"}}):
            return False
        if (type(program["transition"]) is not int or not 0 <= program["transition"] <= 100
                or program["plays"] not in ("loop", "pingpong")
                or program["direction"] not in ("forward", "reverse")):
            return False
        order = ("season", "mood", "nature", "colour", "mine").index(group)
        if order < previous:
            return False
        previous = order
        colours = program["colours"]
        if not isinstance(colours, list) or not (len(colours) == 2 if kind == "still" else 2 <= len(colours) <= 8):
            return False
        if kind == "still":
            if (program["tempo"] is not None or not all(valid_colour(c) for c in colours)
                    or (program["transition"], program["plays"], program["direction"]) != (0, "loop", "forward")):
                return False
        else:
            if (type(program["tempo"]) is not int or not 2 <= program["tempo"] <= 3600
                    or any(not isinstance(c, dict) or "position" not in c
                           or not decimal_number(c["position"], 1)
                           or not valid_colour({k: v for k, v in c.items() if k != "position"}) for c in colours)):
                return False
            if any(a["position"] >= b["position"] for a, b in zip(colours, colours[1:])):
                return False
            if program["plays"] == "loop" and colours[-1]["position"] - colours[0]["position"] >= 1:
                return False
        if type(program["bri"]) is not int or not 1 <= program["bri"] <= 100:
            return False
        season = program["season"]
        if (pid == "birthday" or group == "mine") and season is not None:
            return False
        if season is not None:
            if not isinstance(season, dict) or season.keys() != {"from", "to"}:
                return False
            try:
                if any(not isinstance(v, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", v) for v in season.values()):
                    return False
                start, end = (date.fromisoformat(season[k]) for k in ("from", "to"))
                if not 0 <= (end - start).days <= 92:
                    return False
            except ValueError:
                return False
    return (sum(p["group"] == "mine" for p in programs) <= 32
            and sum(p["group"] != "mine" for p in programs) <= 31)


TOPICS = {lamp: "z2m/example/light/pendant-" + lamp for lamp in ("up", "down")}
COLOUR_KEYS = frozenset(("color", "color_temp", "color_xy", "hue", "saturation", "effect",
                         "scene_recall", "color_temp_step", "color_temp_move", "hue_step", "hue_move"))
LOOKS = {"warm": dict(state="ON", brightness=200, color_temp=427, transition=2),
         "off": dict(state="OFF", transition=2)}
# OPS-866 changes the default look to the chosen favourite. Until then its
# existing physical command is retained, with the v2 canonical look label.
LOOKS["default"] = LOOKS["warm"]
DEVICES = [{"z2m": "example/light/pendant-" + lamp} for lamp in ("up", "down")]
ADDRESSES = ("127.0.0.1",)
ALLOWED_HOSTS = frozenset(host + suffix
                          for host in (*ADDRESSES, "localhost")
                          for suffix in ("", ":8766"))
NETWORKS = tuple(map(ipaddress.ip_network, ("127.0.0.0/8", "::1/128")))


def runtime_options(environ=None):
    """Validate deployment options before opening files or starting devices."""
    source = os.environ if environ is None else environ

    def items(name, default):
        values = tuple(value.strip() for value in source.get(name, default).split(","))
        if not values or any(not value for value in values):
            raise ValueError()
        return values

    def port(name, default):
        value = source.get(name, default)
        if not re.fullmatch(r"[0-9]{1,5}", value) or not 1 <= int(value) <= 65535:
            raise ValueError()
        return int(value)

    addresses = items("FARBSPIEL_LISTEN_ADDRESSES", "127.0.0.1")
    if any(ipaddress.ip_address(address).version != 4 for address in addresses):
        raise ValueError()
    if len(set(addresses)) != len(addresses):
        raise ValueError()
    http_port = port("FARBSPIEL_PORT", "8766")
    hosts = items("FARBSPIEL_ALLOWED_HOSTS", "127.0.0.1,localhost")
    allowed_hosts = set()
    for host in hosts:
        host = host.lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*(?::[0-9]{1,5})?", host):
            raise ValueError()
        if ":" in host:
            if not 1 <= int(host.rsplit(":", 1)[1]) <= 65535:
                raise ValueError()
            allowed_hosts.add(host)
        else:
            allowed_hosts.update((host, host + ":" + str(http_port)))
    networks = tuple(ipaddress.ip_network(value) for value in
                     items("FARBSPIEL_ALLOWED_NETWORKS", "127.0.0.0/8,::1/128"))
    topics = {lamp: source.get("FARBSPIEL_TOPIC_" + lamp.upper(),
                              "z2m/example/light/pendant-" + lamp) for lamp in ("up", "down")}
    if (len(set(topics.values())) != 2 or any(
            not topic or len(topic.encode()) > 512 or topic.endswith("/")
            or re.search(r"[\x00-\x1f\x7f+#]", topic) for topic in topics.values())):
        raise ValueError()
    devices = []
    for lamp in ("up", "down"):
        raw = source.get("FARBSPIEL_DEVICE_" + lamp.upper())
        # Explicit JSON typed union; otherwise topics are <base>/<friendly name>.
        ref = json.loads(raw) if raw is not None else {"z2m": topics[lamp].split("/", 1)[-1]}
        if not valid_device(ref):
            raise ValueError()
        devices.append(ref)
    if devices[0] == devices[1]:
        raise ValueError()
    broker = source.get("FARBSPIEL_MQTT_HOST")
    if broker is not None:
        valid_broker_host(broker)
    paths = {key: Path(source.get(name, default)) for key, name, default in (
        ("credentials_file", "FARBSPIEL_MQTT_CREDENTIALS_FILE", "/run/credentials/farbspiel.service/mqtt"),
        ("state_dir", "FARBSPIEL_STATE_DIRECTORY", "/var/lib/farbspiel"))}
    if any(not path.is_absolute() for path in paths.values()):
        raise ValueError()
    return dict(addresses=addresses, port=http_port, hosts=frozenset(allowed_hosts),
                networks=networks, topics=topics, devices=devices, mqtt_host=broker,
                mqtt_port=port("FARBSPIEL_MQTT_PORT", "1883"), **paths)


def valid_broker_host(host):
    if not isinstance(host, str) or not host:
        raise ValueError()
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if (len(host) > 253 or not all(re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
                                       for label in host.split("."))):
            raise ValueError() from None
    else:
        if address.is_unspecified or address.is_multicast:
            raise ValueError()


def log(message):
    # Call sites use literals only; never interpolate payloads or exceptions.
    print(message, file=sys.stderr, flush=True)


def valid_device(ref):
    if not isinstance(ref, dict) or len(ref) != 1:
        return False
    key, value = next(iter(ref.items()))
    if not isinstance(value, str):
        return False
    if key == "ieee":
        return re.fullmatch(r"0x[0-9a-f]{16}", value) is not None
    if key == "mac":
        return re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", value) is not None
    return key == "z2m" and valid_name(value, 128)


def versioned(value):
    if not isinstance(value, dict):
        raise ValueError()
    if "contract_version" not in value:
        return False
    if type(value["contract_version"]) is not int or value["contract_version"] != 2:
        raise ValueError()
    return True


def valid_settings(value, v2=False):
    if not isinstance(value, dict):
        return False
    try:
        v2 = versioned(value) or v2
    except ValueError:
        return False
    if value.keys() - (DEFAULTS.keys() | {"contract_version"} if v2 else LEGACY_FIELDS):
        return False
    for key, item in value.items():
        if key == "contract_version":
            continue
        if key in ("round", "brightness", "offset", "duration"):
            if type(item) is not int:
                return False
            if key == "round" and not (2 <= item <= 3600 if v2 else 8 <= item <= 300):
                return False
            if key == "brightness" and not (1 <= item <= 100 if v2 else 5 <= item <= 100):
                return False
            if key == "offset" and not (0 <= item <= 359 if v2 else item in (0, 90, 180)):
                return False
            if key == "duration" and not (0 <= item <= 1440 if v2 else item in (0, 15, 30, 60, 120, 180)):
                return False
        elif key == "transition":
            if type(item) is not int or not 0 <= item <= 100:
                return False
        elif type(item) is not str or item not in (
                PROGRAM_BY_ID if key == "program" else LOOKS if key == "end" else
                ("pendant",) if key == "light" else ("loop", "pingpong") if key == "plays" else ("forward", "reverse")):
            return False
    return True


def selected_settings(program, **values):
    scene = PROGRAM_BY_ID[program]
    result = dict(DEFAULTS, program=program)
    result.update({k: scene[k] for k in ("transition", "plays", "direction")})
    result.update(values)
    return result


def boundary_phases(settings, hard=False):
    scene = PROGRAM_BY_ID[settings["program"]]
    if scene["kind"] == "still":
        return []
    positions = [c["position"] for c in scene["colours"]]
    points = set(positions)
    if not hard and settings["transition"]:
        pairs = list(zip(positions, positions[1:]))
        if settings["plays"] == "loop" and positions[-1] - positions[0] < 1:
            pairs.append((positions[-1], positions[0] + 1))
        points.update((a + (b - a) * (1 - settings["transition"] / 100)) % 1 for a, b in pairs)
    if settings["plays"] == "pingpong":
        phases = {v for p in points for v in (p / 2, 1 - p / 2)}
        if not hard:
            phases.update((0, .5))
    else:
        phases = points
    direction = -1 if settings["direction"] == "reverse" else 1
    return sorted({round((direction * p - shift) % 1, 10)
                   for p in phases for shift in (0, settings["offset"] / 360)})


def next_boundary(settings, phase, hard=False):
    u = phase % 1
    distances = [(p-u) % 1 for p in boundary_phases(settings, hard)]
    return min(1 if min(d, 1-d) < 5e-11 else d for d in distances) * settings["round"]


def interval(settings):
    program = PROGRAM_BY_ID[settings["program"]]
    if program["kind"] == "still":
        return None
    if not settings["transition"]:
        phases = boundary_phases(settings, hard=True)
        gaps = [b - a for a, b in zip(phases, phases[1:] + [phases[0] + 1])]
        return max(1.0, settings["round"] * min(gaps))
    return min(4.0, max(1.0, settings["round"] / 24))


def normal_colour(value):
    if "ct" in value:
        return dict(ct=round(value["ct"]))
    return hs(round(value["hue"] % 360, 1) % 360, value["sat"])


def colour_xy(value):
    """xy-srgb-d65-v1: a fixed virtual approximation, not a measured gamut."""
    if "ct" in value:
        t = 1000000 / value["ct"]
        x = (-.2661239e9/t**3 - .2343580e6/t**2 + .8776956e3/t + .179910 if t <= 4000 else
             -3.0258469e9/t**3 + 2.1070379e6/t**2 + .2226347e3/t + .240390)
        y = (-1.1063814*x**3 - 1.34811020*x**2 + 2.18555832*x - .20219683 if t <= 2222 else
             -.9549476*x**3 - 1.37418593*x**2 + 2.09137015*x - .16748867 if t <= 4000 else
             3.0817580*x**3 - 5.87338670*x**2 + 3.75112997*x - .37001483)
        return x, y
    rgb = colorsys.hsv_to_rgb(value["hue"] % 360 / 360, value["sat"] / 100, 1)
    rgb = [c / 12.92 if c <= .04045 else ((c + .055) / 1.055)**2.4 for c in rgb]
    xyz = [sum(a*b for a, b in zip(row, rgb)) for row in (
        (.4124564, .3575761, .1804375), (.2126729, .7151522, .0721750), (.0193339, .1191920, .9503041))]
    return xyz[0] / sum(xyz), xyz[1] / sum(xyz)


def interpolate(a, b, weight):
    # Boundary arithmetic must retain the source form, especially CT stops.
    if weight <= 1e-9:
        return {k: v for k, v in a.items() if k != "position"}
    if weight >= 1 - 1e-9:
        return {k: v for k, v in b.items() if k != "position"}
    if "ct" in a and "ct" in b:
        return dict(ct=round(a["ct"] + (b["ct"] - a["ct"]) * weight))
    if "hue" in a and "hue" in b:
        start = a["hue"] % 360
        delta = round((b["hue"] % 360 - start) % 360, 4)
        if delta > 180:
            delta -= 360
        return hs((start + delta * weight) % 360, a["sat"] + (b["sat"] - a["sat"]) * weight)
    ax, ay = colour_xy(a)
    bx, by = colour_xy(b)
    x, y = ax + (bx - ax) * weight, ay + (by - ay) * weight
    xyz = (x/y, 1, (1-x-y)/y)
    # Numerical inverse of the exact matrix above (double precision).
    rgb = [max(0, sum(a*b for a, b in zip(row, xyz))) for row in (
        (3.2404548360214087, -1.5371388501025751, -.4985315468684809),
        (-.9692663898756537, 1.876010928842491, .04155608234667354),
        (.05564341960421366, -.20402585426769815, 1.0572251624579287))]
    scale = max(1, *rgb)
    rgb = [c / scale for c in rgb]
    rgb = [12.92*c if c <= .0031308 else 1.055*c**(1/2.4)-.055 for c in rgb]
    hue, sat, _ = colorsys.rgb_to_hsv(*rgb)
    return hs(hue * 360, round(sat * 100, 6))


def track(scene, phase, settings):
    """Return the unrounded ideal colour and whether this track point blends."""
    stops = scene["colours"]
    pairs = list(zip(stops, stops[1:]))
    if settings["plays"] == "loop":
        pairs.append((stops[-1], dict(stops[0], position=stops[0]["position"] + 1)))
    points = [c["position"] for c in stops]
    points += [a["position"] + (b["position"]-a["position"])*(1-settings["transition"]/100) for a,b in pairs]
    points += [b["position"] for _, b in pairs]
    q = phase % 1
    if min(q, 1-q) < 5e-11:
        q = 0.0
    if settings["direction"] == "reverse":
        q = (-q) % 1
    # Scheduler boundaries round phase to ten decimals (up to 5e-11 error).
    # Snap in phase space with a small float margin before pingpong doubles it.
    phases = points if settings["plays"] == "loop" else [v for p in points for v in (p/2, 1-p/2)]
    q = next((p % 1 for p in phases if abs((q-p+.5) % 1-.5) < 1e-10), q)
    x = q if settings["plays"] == "loop" else 1 - abs(2*q - 1)
    # Snap boundary noise only; rounding every ideal coordinate biases hue
    # half-ties (for example the agreed sea 168.75 -> 168.8 diagnostic).
    if settings["plays"] == "loop":
        if x < stops[0]["position"] and stops[0]["position"]-x >= 5e-11:
            x += 1
    x = next((p for p in points if abs(x-p) < 5e-11), x)
    if settings["plays"] == "pingpong":
        if x <= stops[0]["position"]:
            return interpolate(stops[0], stops[0], 0), False
        if x >= stops[-1]["position"]:
            return interpolate(stops[-1], stops[-1], 0), False
    for a, b in pairs:
        start, end = a["position"], b["position"]
        if start <= x < end:
            s = settings["transition"] / 100
            t = (x-start) / (end-start)
            weight = 0 if not s else max(0, min(1, (t-(1-s))/s))
            return interpolate(a, b, weight), bool(s and t >= 1-s)
    # Only the zero-length 0/1 loop seam reaches here.
    return interpolate(stops[0], stops[0], 0), False


def colour(program, phase, settings=None):
    scene = PROGRAM_BY_ID[program]
    if scene["kind"] == "still":
        return normal_colour(scene["colours"][0])
    return normal_colour(track(scene, phase, settings or selected_settings(program))[0])


def step_delay(settings, phase):
    if PROGRAM_BY_ID[settings["program"]]["kind"] == "still":
        return None
    boundary = next_boundary(settings, phase, hard=not settings["transition"])
    return max(1.0, min(interval(settings), boundary)) if settings["transition"] else boundary


def step_payloads(settings, phase):
    scene = PROGRAM_BY_ID[settings["program"]]
    kind, stops = scene["kind"], scene["colours"]
    horizon = (min(interval(settings), next_boundary(settings, phase)) if kind != "still" else 0)
    payloads = {}
    for lamp in TOPICS:
        offset = settings["offset"] / 360 if lamp == "down" else 0
        if kind == "still":
            value = normal_colour(stops[0 if lamp == "up" else 1])
        else:
            # Classify the following open interval, including reverse holds.
            _, blending = track(scene, phase + offset + min(horizon / settings["round"] / 2, 1e-8), settings)
            value = colour(scene["id"], phase + offset + (horizon / settings["round"] if blending else 0), settings)
            if (blending and settings["plays"] == "loop" and settings["direction"] == "forward"
                    and stops[0]["position"] == 0 and stops[-1]["position"] == 1
                    and round((phase + offset + horizon / settings["round"]) % 1, 10) in (0, 1)):
                # Reach the last endpoint before the zero-length hard seam;
                # the next eligible batch performs the cut to the first.
                value = normal_colour(stops[-1])
        colour_payload = (dict(color_temp=value["ct"]) if "ct" in value else
                          dict(color=dict(hue=value["hue"], saturation=value["sat"])))
        payloads[lamp] = dict(state="ON", brightness=max(1, round(settings["brightness"] * 254 / 100)),
                              **colour_payload, transition=horizon if kind != "still" and blending else 0.3)
    return payloads


def credential_value(value):
    # The assignment has started a word. Only unquoted, unescaped whitespace
    # can introduce a comment; even a leading # in its value is literal.
    quote, escaped, boundary = None, False, False
    for index, char in enumerate(value):
        if escaped:
            escaped = False
            boundary = False
        elif char == "\\" and quote != "'":
            escaped = True
            boundary = False
        elif char == quote:
            quote = None
        elif quote is None:
            if char in ("'", '"'):
                quote = char
                boundary = False
            elif char == "#" and boundary:
                value = value[:index]
                break
            else:
                boundary = char.isspace()
    parts = shlex.split(value, comments=False, posix=True)
    if len(parts) != 1:
        raise ValueError()
    return parts[0]


def credentials(text, broker_host=None):
    values = {}
    try:
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].lstrip()
            key, sep, value = line.partition("=")
            key = key.strip()
            if not sep or key not in ("MQTT_HOST", "MQTT_USER", "MQTT_PASS"):
                continue
            values[key] = credential_value(value)
        host = broker_host if broker_host is not None else values.get("MQTT_HOST", "127.0.0.1")
        valid_broker_host(host)
        if broker_host is None and host != "localhost":
            if not ipaddress.ip_address(host).is_loopback:
                raise ValueError()
        if not values.get("MQTT_USER") or not values.get("MQTT_PASS"):
            raise ValueError()
        return host, values["MQTT_USER"], values["MQTT_PASS"]
    except Exception:
        log("farbspiel: credential configuration invalid")
        raise ValueError("farbspiel: credential configuration invalid") from None


def foreign_summary(topic_suffix, payload):
    """Keep only two bounded summaries, never payloads or an unbounded queue."""
    has_colour = topic_suffix.split("/", 1)[0] in COLOUR_KEYS
    state = None
    try:
        if len(payload) > 4096:
            raise ValueError()
        text = payload.decode("utf-8").strip()
        if text.upper() in ("ON", "OFF", "TOGGLE"):
            state = text.upper()
        else:
            value = json.loads(text)
            if isinstance(value, str) and value.upper() in ("ON", "OFF", "TOGGLE"):
                state = value.upper()
            elif isinstance(value, dict):
                has_colour |= bool(value.keys() & COLOUR_KEYS)
                if isinstance(value.get("state"), str) and value["state"].upper() in ("ON", "OFF", "TOGGLE"):
                    state = value["state"].upper()
                if type(value.get("brightness")) in (int, float):
                    if value["brightness"] == 0:
                        state = "OFF"
                    elif value["brightness"] > 0 and "state" not in value:
                        state = "ON"
            elif topic_suffix == "brightness" and type(value) in (int, float):
                if value == 0:
                    state = "OFF"
                elif value > 0:
                    state = "ON"
            else:
                raise ValueError()
    except Exception:
        # An opaque command must stop play without a speculative warm overwrite.
        has_colour = True
    return state, has_colour


class StaleOperation(Exception):
    pass


class Controller:
    def __init__(self, client, state_dir, clock=time, sleep=None, devices=None):
        self.client, self.state_dir, self.clock = client, Path(state_dir), clock
        self.lock = threading.Lock()
        # Serialize foreign processing with each handoff, outside the state
        # lock. RLock also permits synchronous callbacks in injected clients.
        self.handoff = threading.RLock()
        self.wake = threading.Event()
        self.sleep = sleep or self.wake.wait
        self.settings = DEFAULTS.copy()
        self.devices = deepcopy(DEVICES if devices is None else devices)
        if (len(self.devices) != 2 or not all(valid_device(d) for d in self.devices)
                or self.devices[0] == self.devices[1]):
            raise ValueError()
        self.library_revision = 0
        self.legacy_backup = None
        self.last_end = None
        self.running = self.connected = self.closing = False
        self.started_at = self.started_mono = self.end_mono = None
        self.phase, self.phase_at = 0.0, clock.monotonic()
        self.last_step, self.last_look, self.next_step = -math.inf, -math.inf, 0.0
        self.last_warm = -math.inf
        self.sent = None
        self.operations = {}  # Insertion order is the bounded client LRU.
        self.generation = 0
        self.pending = self.foreign = None
        self.receipts = []  # At most one pair in flight; no disconnected backlog.
        self.still_step = None  # Confirmed lamps and bounded receipts for one still step.
        self.lamps = dict.fromkeys(TOPICS, "unknown")
        self.thread = None
        self.dirty = False
        self.busy = False
        self._load()

    def _load(self):
        try:
            fd = os.open(self.state_dir / "settings.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError()
                raw = stream.read(STATUS_LIMIT + 1)
            if len(raw) > STATUS_LIMIT:
                raise ValueError()
            data = json.loads(raw.decode("utf-8"))
            settings, last = data["settings"], data["last_end"]
            if "storage_version" not in data:
                if (data.keys() != {"settings", "last_end"} or not valid_settings(settings)
                        or settings.keys() != LEGACY_FIELDS):
                    raise ValueError()
                settings = selected_settings(settings["program"], **{k: v for k, v in settings.items() if k != "program"})
                self.legacy_backup = raw
            else:
                keys = {"storage_version", "library_revision", "settings", "last_end", "scenes",
                        "builtin_overrides", "hidden_builtins", "favourites", "chosen"}
                if (data.keys() != keys or type(data["storage_version"]) is not int or data["storage_version"] != 2
                        or not valid_settings(settings, v2=True) or settings.keys() != DEFAULTS.keys()
                        or settings["end"] not in ("default", "off")
                        or type(data["library_revision"]) is not int or data["library_revision"] < 0
                        or data["scenes"] != [] or data["builtin_overrides"] != {} or data["hidden_builtins"] != []
                        or data["favourites"] != FAVOURITES or data["chosen"] != "4"
                        or any(not valid_colour(v["colour"]) for v in data["favourites"])):
                    raise ValueError()
            if last is not None and not (
                    isinstance(last, dict) and last.keys() == {"at", "reason", "look"}
                    and type(last["at"]) in (int, float) and math.isfinite(last["at"])
                    and last["reason"] in ("user", "timer", "foreign", "shutdown")
                    and last["look"] in (("warm", "default", "off", "none") if "storage_version" not in data else ("default", "off", "none"))):
                raise ValueError()
            settings["end"] = "default" if settings["end"] == "warm" else settings["end"]
            if last is not None and last["look"] == "warm":
                last = dict(last, look="default")
            self.settings, self.last_end = settings, last
            self.library_revision = data.get("library_revision", 0)
        except FileNotFoundError:
            pass
        except Exception:
            self.legacy_backup = None
            log("farbspiel: saved state invalid; using defaults")

    def _save(self):
        # Only the worker writes. Changes made during fsync stay dirty for its
        # next pass; HTTP and MQTT never wait for disk while holding a lock.
        with self.lock:
            if not self.dirty:
                return
            data = dict(storage_version=2, library_revision=self.library_revision,
                        settings=self.settings.copy(), last_end=deepcopy(self.last_end), scenes=[],
                        builtin_overrides={}, hidden_builtins=[], favourites=deepcopy(FAVOURITES), chosen="4")
            self.dirty = False
        temporary = None
        try:
            destination = self.state_dir / "settings.json"
            if destination.is_symlink():
                raise ValueError()
            if self.legacy_backup is not None:
                # Atomic, create-only backup of the valid pre-migration image.
                fd, temporary = tempfile.mkstemp(prefix=".settings-", dir=self.state_dir)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(self.legacy_backup)
                    stream.flush()
                    os.fsync(stream.fileno())
                try:
                    os.link(temporary, self.state_dir / "settings-v1.json", follow_symlinks=False)
                except FileExistsError:
                    backup = self.state_dir / "settings-v1.json"
                    if backup.is_symlink() or not backup.is_file():
                        raise ValueError() from None
                os.unlink(temporary)
                temporary = None
                directory = os.open(self.state_dir, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
                self.legacy_backup = None
            fd, temporary = tempfile.mkstemp(prefix=".settings-", dir=self.state_dir)
            with os.fdopen(fd, "w") as stream:
                json.dump(data, stream, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, destination)
            directory = os.open(self.state_dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except Exception:
            log("farbspiel: state persistence failed")
        finally:
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

    def _advance(self, now):
        if self.running:
            until = min(now, self.end_mono) if self.end_mono is not None else now
            self.phase = (self.phase + max(0, until - self.phase_at) / self.settings["round"]) % 1
        self.phase_at = now

    def _end(self, reason, look, now):
        self.running = False
        self.sent = None
        self.still_step = None
        self.started_at = self.started_mono = self.end_mono = None
        self.last_end = dict(at=self.clock.time(), reason=reason, look=look)
        self.generation += 1
        self.foreign = None
        self.pending = None if look == "none" else dict(
            reason=reason, look=look, due=max(now, self.last_look + 1), expires=now + 600, first=True,
            repeat=self.connected and reason in ("user", "timer"))
        self.dirty = True
        self.wake.set()

    def _timer(self, now):
        if self.running and self.end_mono is not None and now >= self.end_mono:
            deadline = self.end_mono
            self._end("timer", self.settings["end"], now)
            # Reconnection grace starts at the end time, not at a later tick.
            if not self.connected:
                self.pending["expires"] = deadline + 600

    def _status(self):
        timestamp = self.clock.time()
        playback = dict(running=self.running, started_at=self.started_at,
                    ends_at=(self.started_at + self.settings["duration"] * 60
                             if self.running and self.settings["duration"] else None),
                    last_end=deepcopy(self.last_end),
                    settings=self.settings.copy(), now=dict(phase=self.phase, interval=interval(self.settings),
                                                           sent=deepcopy(self.sent)),
                    lamps=self.lamps.copy(), mqtt="connected" if self.connected else "disconnected",
                    favourites=deepcopy(FAVOURITES), chosen="4")
        result = dict(contract_version=2, library_revision=self.library_revision, library_pending=False,
                      server_time=timestamp, **playback, programs=catalogue(timestamp), hidden_programs=[],
                      lights=[dict(id="pendant", name="Pendant", kind="pendant",
                                   state="ready" if self.connected and not self.closing else "offline",
                                   devices=deepcopy(self.devices), playback=deepcopy(playback))])
        if len(json.dumps(result, allow_nan=False).encode()) > STATUS_LIMIT:
            raise ValueError()
        return result

    def status(self):
        with self.lock:
            now = self.clock.monotonic()
            self._advance(now)
            self._timer(now)
            return self._status()

    def _operation(self, operation, kind):
        # Called with the state lock held, together with validation and effect.
        if operation is None:
            return
        client, number = operation
        previous = self.operations.pop(client, {})
        self.operations[client] = previous
        if len(self.operations) > 32:
            self.operations.pop(next(iter(self.operations)))
        if number <= previous.get(kind, 0):
            raise StaleOperation()
        previous[kind] = number

    def _request_step(self, now):
        self.still_step = None
        self.next_step = now
        program = PROGRAM_BY_ID[self.settings["program"]]
        if program["kind"] != "still" and not self.settings["transition"]:
            earliest = max(now, self.last_step + 1)
            future_phase = self.phase + (earliest-now) / self.settings["round"]
            boundary = earliest + next_boundary(self.settings, future_phase, hard=True)
            # An extra settings step must leave the next slot its full floor.
            self.next_step = earliest if boundary - earliest + 1e-9 >= 1 else boundary

    def configure(self, changes, operation=None):
        with self.lock:
            self._operation(operation, "settings")
            if not valid_settings(changes):
                raise ValueError()
            changes = changes.copy()
            changes.pop("contract_version", None)
            changes.pop("light", None)
            if "program" in changes:
                scene = PROGRAM_BY_ID[changes["program"]]
                changes = {**{k: scene[k] for k in ("transition", "plays", "direction")}, **changes}
            if changes.get("end") == "warm":
                changes["end"] = "default"
            now = self.clock.monotonic()
            self._advance(now)
            repaint = any(self.settings[k] != v for k, v in changes.items() if k in ("program", "brightness"))
            self.settings.update(changes)
            if self.running:
                self.end_mono = (self.started_mono + self.settings["duration"] * 60
                                 if self.settings["duration"] else None)
                if "duration" in changes and self.end_mono is not None:
                    self.end_mono = max(now, self.end_mono)
                self._timer(now)
            if PROGRAM_BY_ID[self.settings["program"]]["kind"] != "still" or repaint:
                self._request_step(now)
            self.dirty = True
            result = self._status()
        self.wake.set()
        return result

    def start(self, operation=None, value=None):
        with self.lock:
            self._operation(operation, "play")
            value = {} if value is None else value
            v2 = versioned(value)
            if value.keys() - ({"contract_version", "light"} if v2 else set()) or value.get("light", "pendant") != "pendant":
                raise ValueError()
            if not self.connected or self.closing:
                raise ConnectionError()
            now = self.clock.monotonic()
            self._advance(now)
            self._timer(now)
            self.running = True
            self.sent = None
            self.started_at, self.started_mono = self.clock.time(), now
            self.end_mono = now + self.settings["duration"] * 60 if self.settings["duration"] else None
            self.pending = self.foreign = None
            self.generation += 1
            self._request_step(now)
            result = self._status()
        self.wake.set()
        return result

    def stop(self, look, operation=None):
        with self.lock:
            self._operation(operation, "play")
            if isinstance(look, dict):
                v2 = versioned(look)
                if look.keys() - ({"contract_version", "light", "look"} if v2 else {"look"}) or look.get("light", "pendant") != "pendant":
                    raise ValueError()
                look = look.get("look")
                if not v2 and look not in ("warm", "off"):
                    raise ValueError()
            if type(look) is not str or look not in LOOKS:
                raise ValueError()
            look = "default" if look == "warm" else look
            if not self.connected or self.closing:
                raise ConnectionError()
            now = self.clock.monotonic()
            self._advance(now)
            self._end("user", look, now)
            result = self._status()
        self.wake.set()
        return result

    def connection(self, connected):
        with self.lock:
            now = self.clock.monotonic()
            self._advance(now)
            if not connected:
                self.connected = False
            self._timer(now)
            self.connected = connected
            self.generation += 1
            if not connected:
                self.lamps = dict.fromkeys(TOPICS, "unknown")
                self.receipts = []
                self.still_step = None
                self.busy = False
                self.foreign = None
                if self.pending is not None:
                    if self.pending["reason"] == "timer" and self.pending["first"]:
                        self.pending["repeat"] = False
                    else:
                        self.pending = None
            else:
                self._request_step(now)
        self.wake.set()

    def message(self, topic, payload, retained=False):
        for lamp, base in TOPICS.items():
            if topic == base + "/availability":
                try:
                    if len(payload) > 4096:
                        return
                    text = payload.decode().strip()
                    value = text if text in ("online", "offline") else json.loads(text).get("state")
                    if value in ("online", "offline"):
                        with self.lock:
                            self.lamps[lamp] = value
                except Exception:
                    pass
                return
            root = base + "/set"
            if retained or not (topic == root or topic.startswith(root + "/")):
                continue
            arrived = self.clock.monotonic()
            with self.handoff, self.lock:
                now = self.clock.monotonic()
                self._advance(now)
                # Even while idle, a foreign message invalidates a delayed look.
                self.pending = None
                self.generation += 1
                was_running = self.running
                if was_running:
                    self._end("foreign", "none", now)
                if self.foreign is None and (was_running or arrived - self.last_warm < 1.0):
                    self.foreign = dict(due=arrived + 0.7, lamps={}, off_only=not was_running,
                                        correct_off=arrived - max(self.last_step, self.last_warm) < 1.0)
                if self.foreign is not None:
                    state, coloured = foreign_summary(topic[len(root):].lstrip("/"), payload)
                    summary = self.foreign["lamps"].setdefault(lamp, dict(state=None, colour=False))
                    if state == "TOGGLE":
                        state = "ON" if summary["state"] == "OFF" else "OFF"
                    if state is not None:
                        summary["state"] = state
                    summary["colour"] |= coloured
                    self.foreign["due"] = arrived + 0.7
            self.wake.set()
            return

    def shutdown(self):
        with self.lock:
            if self.closing:
                return
            now = self.clock.monotonic()
            self._advance(now)
            self.closing = True
            if self.running:
                self._end("shutdown", self.settings["end"], now)
            else:
                self.foreign = None
                if self.pending is not None and self.pending["first"]:
                    self.pending["repeat"] = False
                else:
                    self.pending = None
        self.wake.set()

    def tick(self):
        try:
            self._tick()
        finally:
            self._save()

    def _check_still_receipts(self):
        with self.lock:
            step = self.still_step
            receipts = list(step["receipts"].items()) if step is not None else []
        confirmed, failed = {}, []
        for lamp, (receipt, colour) in receipts:
            try:
                if receipt.is_published():
                    confirmed[lamp] = colour
            except Exception:
                failed.append(lamp)
                log("farbspiel: MQTT publish failed")
        with self.lock:
            if step is not None and step is self.still_step:
                step["sent"].update(confirmed)
                for lamp in (*confirmed, *failed):
                    step["receipts"].pop(lamp, None)
                if step["sent"].keys() == TOPICS.keys():
                    self.sent = dict(step["sent"], **step["settings"])
                    self.next_step = math.inf

    def _tick(self):
        # Paho calls and receipt inspection are outside the controller lock.
        try:
            self.busy = any(not receipt.is_published() for receipt in self.receipts)
        except Exception:
            self.busy = False
            self.receipts = []
            log("farbspiel: MQTT publish failed")
        if not self.busy:
            self.receipts = []
        self._check_still_receipts()
        with self.lock:
            now = self.clock.monotonic()
            self._advance(now)
            self._timer(now)
            if not self.connected or (self.busy and not self.closing):
                return
            payloads = {}
            pending = None
            step = False
            still_step = None
            if self.pending is not None and now >= max(self.pending["due"], self.last_look + 1):
                pending = self.pending
                if now <= pending["expires"]:
                    payloads = dict.fromkeys(TOPICS, LOOKS[pending["look"]])
                else:
                    self.pending = None
            elif self.foreign is not None and now >= self.foreign["due"]:
                for lamp, summary in self.foreign["lamps"].items():
                    if summary["state"] == "OFF":
                        if self.foreign["correct_off"]:
                            payloads[lamp] = dict(state="OFF")
                    elif not self.foreign["off_only"] and not summary["colour"]:
                        payloads[lamp] = dict(color_temp=427, transition=2)
                self.foreign = None
            elif self.running and now >= self.last_step + 1.0 and now + 1e-9 >= self.next_step:
                # Keep the payloads and their settings from the same locked step.
                step_settings = {key: self.settings[key] for key in SENT_FIELDS}
                payloads = step_payloads(step_settings, self.phase)
                step = True
                delay = step_delay(self.settings, self.phase)
                program = PROGRAM_BY_ID[self.settings["program"]]
                if program["kind"] == "still":
                    if self.still_step is None:
                        self.still_step = dict(settings=step_settings, payloads=payloads,
                                               sent={}, receipts={}, attempts=0)
                    still_step = self.still_step
                    step_settings = still_step["settings"]
                    payloads = {lamp: payload for lamp, payload in still_step["payloads"].items()
                                if lamp not in still_step["sent"]}
                    # Replace only unconfirmed receipts at a bounded retry deadline.
                    still_step["receipts"] = {}
                    delay = (2, 5, 10, 30)[min(still_step["attempts"], 3)]
                    still_step["attempts"] += 1
                self.next_step = now + delay if delay is not None else math.inf
            generation = self.generation
        if payloads:
            self.receipts = []
            failed = False
            handed = False
            sent = {}
            for lamp, payload in payloads.items():
                with self.handoff:
                    with self.lock:
                        if generation != self.generation or not self.connected:
                            break
                        if not handed:
                            if step:
                                self.last_step = self.clock.monotonic()
                            elif pending is not None:
                                self.last_look = self.clock.monotonic()
                        if pending is not None and pending["look"] == "default":
                            self.last_warm = self.clock.monotonic()
                    handed = True
                    try:
                        receipt = self.client.publish(TOPICS[lamp] + "/set", json.dumps(payload), qos=0, retain=False)
                        if receipt.rc == 0:
                            with self.lock:
                                if generation == self.generation and self.connected:
                                    if still_step is None:
                                        self.receipts.append(receipt)
                                    if step:
                                        sent[lamp] = (dict(ct=payload["color_temp"]) if "color_temp" in payload else
                                                      hs(payload["color"]["hue"], payload["color"]["saturation"]))
                                        if still_step is not None and still_step is self.still_step:
                                            still_step["receipts"][lamp] = (receipt, sent[lamp])
                        else:
                            failed = True
                    except Exception:
                        failed = True
                        log("farbspiel: MQTT publish failed")
                    if failed and still_step is None:
                        break
            if step and still_step is None:
                with self.lock:
                    if generation == self.generation and sent.keys() == TOPICS.keys():
                        self.sent = dict(sent, **step_settings)
            self._check_still_receipts()
            if pending is not None:
                with self.lock:
                    if generation == self.generation and self.pending is pending:
                        if failed and pending["first"] and pending["reason"] == "timer" and not self.closing:
                            pending.update(repeat=False, due=self.last_look + 1)
                        elif not failed and pending["first"] and pending["repeat"]:
                            pending.update(first=False, due=self.last_look + 1)
                        else:
                            self.pending = None
            self.busy = bool(self.receipts)

    def _wait_timeout(self):
        with self.lock:
            now = self.clock.monotonic()
            if self.dirty or self.closing:
                return 0
            due = [self.end_mono] if self.running and self.end_mono is not None else []
            if self.connected:
                if self.busy:
                    due.append(now + 0.05)
                else:
                    if self.still_step is not None and self.still_step["receipts"]:
                        due.append(now + 0.05)
                    if self.pending is not None:
                        due.append(max(self.pending["due"], self.last_look + 1))
                    if self.foreign is not None:
                        due.append(self.foreign["due"])
                    if self.running and math.isfinite(self.next_step):
                        due.append(max(self.next_step, self.last_step + 1))
            return max(0, min(due) - now) if due else None

    def _work(self):
        while True:
            self.wake.clear()
            try:
                self.tick()
            except Exception:
                log("farbspiel: worker tick failed")
            if self.closing:
                # SIGTERM can arrive during the preceding tick, after it chose
                # a step. Drain the new shutdown intent before leaving the worker.
                try:
                    self.tick()
                except Exception:
                    log("farbspiel: shutdown publish incomplete")
                deadline = self.clock.monotonic() + 2.0
                # Respect the look floor, including an unsent idle user look.
                while True:
                    with self.lock:
                        self.wake.clear()
                        due = max(self.pending["due"], self.last_look + 1) if self.connected and self.pending is not None else None
                    if due is None or not self.clock.monotonic() < due < deadline:
                        break
                    self.sleep(due - self.clock.monotonic())
                    try:
                        self.tick()
                    except Exception:
                        log("farbspiel: shutdown publish incomplete")
                self._save()
                for receipt in self.receipts:
                    try:
                        remaining = deadline - self.clock.monotonic()
                        if remaining > 0:
                            receipt.wait_for_publish(timeout=remaining)
                    except Exception:
                        log("farbspiel: shutdown publish incomplete")
                return
            self.sleep(self._wait_timeout())

    def start_worker(self):
        self.thread = threading.Thread(target=self._work, name="farbspiel", daemon=True)
        self.thread.start()


class MQTT:
    """MQTT v5 and accepted noLocal subscriptions are prerequisites for play."""
    def __init__(self, auth, controller_factory, mqtt_module=None, port=1883):
        if mqtt_module is None:
            import paho.mqtt.client as mqtt_module
        mqtt = mqtt_module
        self.client = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                                  protocol=mqtt.MQTTv5, reconnect_on_failure=True)
        self.client.suppress_exceptions = True
        self.client.disable_logger()
        self.client.max_queued_messages_set(2)
        self.client.username_pw_set(auth[1], auth[2])
        self.client.reconnect_delay_set(min_delay=1, max_delay=2)
        self.controller = controller_factory(self.client)
        self.sub_mid = None
        self.options = mqtt.SubscribeOptions(qos=0, noLocal=True)
        self.client.on_connect = self.on_connect
        self.client.on_subscribe = self.on_subscribe
        self.client.on_disconnect = lambda *args: self.controller.connection(False)
        self.client.on_message = lambda client, userdata, msg: self.controller.message(msg.topic, msg.payload, msg.retain)
        self.client.connect_async(auth[0], port=port, keepalive=30, clean_start=True)

    def on_connect(self, client, userdata, flags, reason, properties):
        self.controller.connection(False)
        self.sub_mid = None
        if getattr(reason, "value", reason) != 0 or getattr(properties, "WildcardSubscriptionAvailable", 1) == 0:
            return
        try:
            subscriptions = [(base + suffix, self.options) for base in TOPICS.values()
                             for suffix in ("/set/#", "/availability")]
            result, mid = client.subscribe(subscriptions)
            if result == 0:
                self.sub_mid = mid
        except Exception:
            log("farbspiel: MQTT subscription failed")

    def on_subscribe(self, client, userdata, mid, reasons, properties):
        if mid != self.sub_mid:
            return
        self.sub_mid = None
        # V5 has no separate noLocal capability bit. A successful SUBACK for
        # these non-shared subscriptions confirms acceptance by a compliant broker.
        self.controller.connection(len(reasons) == 4 and all(getattr(r, "value", r) == 0 for r in reasons))


def load_page(path=None):
    if path is None:
        if "FARBSPIEL_PAGE_FILE" not in os.environ:
            return load_page(Path(__file__).with_name("farbspiel-page.html"))
        configured = os.environ.get("FARBSPIEL_PAGE_FILE", "")
        normalized = os.path.normpath(configured)
        if not normalized.startswith("/nix/store/"):
            raise ValueError()
        name = Path(normalized).name
        if (configured != normalized or normalized != "/nix/store/" + name
                or re.fullmatch(r"[0-9a-z]{32}-farbspiel-page\.html", name) is None):
            raise ValueError()
        path = Path("/nix/store/" + name)
    page = Path(path).read_bytes()
    scripts = re.findall(rb"<script\b[^>]*>(.*?)</script\b[^>]*>", page, re.S | re.I)
    if len(scripts) != 1 or re.search(rb"<script\b[^>]*\bsrc\s*=", page, re.I):
        raise ValueError()
    digest = base64.b64encode(hashlib.sha256(scripts[0]).digest()).decode()
    return page, ("default-src 'none'; script-src 'sha256-" + digest + "' 'self'; style-src 'unsafe-inline'; "
                  "img-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def load_scene(path=None):
    if path is None:
        if "FARBSPIEL_SCENE_FILE" not in os.environ:
            # The checkout contains the source module; production supplies a
            # checked, self-contained bundle through the store-path option.
            return None, None
        configured = os.environ.get("FARBSPIEL_SCENE_FILE", "")
        normalized = os.path.normpath(configured)
        if not normalized.startswith("/nix/store/"):
            raise ValueError()
        name = Path(normalized).name
        if (configured != normalized or normalized != "/nix/store/" + name
                or re.fullmatch(r"[0-9a-z]{32}-farbspiel-scene\.js", name) is None):
            raise ValueError()
        path = Path("/nix/store/" + name)
    try:
        # Bound the read as well as the accepted size; this asset is optional.
        with Path(path).open("rb") as source:
            scene = source.read(4 * 1024 * 1024 + 1)
        if 0 < len(scene) <= 4 * 1024 * 1024:
            return scene, '"' + hashlib.sha256(scene).hexdigest() + '"'
    except OSError:
        pass
    log("farbspiel: scene unavailable; /scene.js returns 404")
    return None, None


def allowed_peer(address):
    try:
        peer = ipaddress.ip_address(address)
        return any(peer in network for network in NETWORKS)
    except ValueError:
        return False


def allowed_request(headers):
    hosts = headers.get_all("Host", [])
    return (len(hosts) == 1 and hosts[0].lower() in ALLOWED_HOSTS
            and headers.get_all("Sec-Fetch-Site", []) in ([], ["same-origin"], ["none"])
            and headers.get_all("Origin", []) in ([], ["http://" + hosts[0].lower()]))


class Handler(BaseHTTPRequestHandler):
    server_version = "Farbspiel"
    sys_version = ""
    scene_write_timeout = 30

    def setup(self):
        self.request.settimeout(5)
        super().setup()

    def log_message(self, *args):
        pass

    def send_error(self, code, message=None, explain=None):
        self.reply(dict(error="bad_request"), code)

    def reply(self, value, code=200, html=False):
        body = value if html else json.dumps(value, allow_nan=False).encode()
        self.close_connection = True
        try:
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8" if html else "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if html:
                self.send_header("Content-Security-Policy", self.server.csp)
                self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            # Headers may already be on the wire; never splice in an error reply.
            return

    def do_OPTIONS(self):
        self.send_error(403)

    def do_GET(self):
        self.handle_api()

    def do_POST(self):
        self.handle_api()

    def scene(self):
        if self.server.scene is None:
            self.send_error(404)
            return
        cached = self.headers.get_all("If-None-Match", []) == [self.server.scene_etag]
        self.close_connection = True
        deadline = time.monotonic() + self.scene_write_timeout
        try:
            self.connection.settimeout(self.scene_write_timeout)
            self.send_response(304 if cached else 200)
            self.send_header("Content-Type", "text/javascript; charset=utf-8")
            if not cached:
                self.send_header("Content-Length", str(len(self.server.scene)))
            self.send_header("Cache-Control", "no-cache")
            self.send_header("ETag", self.server.scene_etag)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("Content-Security-Policy", "default-src 'none'")
            self.end_headers()
            if not cached:
                for offset in range(0, len(self.server.scene), 64 * 1024):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return
                    # sendall's timeout covers the whole chunk, including a
                    # peer accepting occasional bytes. No writer thread needed.
                    self.connection.settimeout(remaining)
                    self.wfile.write(self.server.scene[offset:offset + 64 * 1024])
        except OSError:
            return

    def handle_api(self):
        try:
            if not allowed_peer(self.client_address[0]) or not allowed_request(self.headers):
                self.send_error(403)
                return
            if "?" in self.path or "#" in self.path:
                self.send_error(400)
                return
            controller = self.server.controller
            if self.command == "GET":
                if self.path == "/":
                    self.reply(self.server.page, html=True)
                elif self.path == "/scene.js":
                    self.scene()
                elif self.path == "/api/status":
                    self.reply(controller.status())
                else:
                    self.send_error(404)
                return
            if self.headers.get_all("X-Farbspiel", []) != ["1"]:
                self.send_error(403)
                return
            operations = self.headers.get_all("X-Farbspiel-Op", [])
            operation = None
            if operations:
                if len(operations) != 1:
                    raise ValueError()
                match = re.fullmatch(r"([0-9a-f]{16})\.([1-9][0-9]{0,8})", operations[0])
                if match is None:
                    raise ValueError()
                operation = (match[1], int(match[2]))
            lengths = self.headers.get_all("Content-Length", [])
            if (self.headers.get_all("Content-Type", []) != ["application/json"]
                    or self.headers.get_all("Transfer-Encoding", [])
                    or len(lengths) != 1 or re.fullmatch(r"[0-9]{1,4}", lengths[0]) is None
                    or int(lengths[0]) > 1024):
                raise ValueError()
            body = self.rfile.read(int(lengths[0]))
            if len(body) != int(lengths[0]):
                raise ValueError()
            if not body and self.path != "/api/start":
                raise ValueError()
            value = json.loads(body) if body else {}
            if not isinstance(value, dict):
                raise ValueError()
            if self.path == "/api/settings":
                self.reply(controller.configure(value, operation))
            elif self.path == "/api/start":
                self.reply(controller.start(operation, value))
            elif self.path == "/api/stop":
                self.reply(controller.stop(value, operation))
            else:
                self.send_error(404)
        except StaleOperation:
            self.reply(dict(error="stale"), 409)
        except (ValueError, TypeError, UnicodeError):
            self.send_error(400)
        except ConnectionError:
            self.reply(dict(error="mqtt_disconnected"), 503)
        except Exception:
            log("farbspiel: HTTP request failed")
            self.reply(dict(error="internal"), 500)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        if sys.platform == "linux":
            self.socket.setsockopt(socket.IPPROTO_IP, getattr(socket, "IP_FREEBIND", 15), 1)
        super().server_bind()

    def handle_error(self, request, client_address):
        log("farbspiel: HTTP request failed")


def serve():
    global TOPICS, ALLOWED_HOSTS, NETWORKS
    options = runtime_options()
    TOPICS, ALLOWED_HOSTS, NETWORKS = options["topics"], options["hosts"], options["networks"]
    page, csp = load_page()
    scene, scene_etag = load_scene()
    auth = credentials(options["credentials_file"].read_text(), options["mqtt_host"])
    mqtt = MQTT(auth, lambda client: Controller(client, options["state_dir"], devices=options["devices"]), port=options["mqtt_port"])
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *args: stop.set())
    with ExitStack() as stack:
        servers = [stack.enter_context(Server((address, options["port"]), Handler))
                   for address in options["addresses"]]
        for server in servers:
            server.controller, server.page, server.csp = mqtt.controller, page, csp
            server.scene, server.scene_etag = scene, scene_etag
            threading.Thread(target=server.serve_forever, daemon=True).start()
        mqtt.client.loop_start()
        mqtt.controller.start_worker()
        log("farbspiel: UI/API listening")
        try:
            stop.wait()
        finally:
            mqtt.controller.shutdown()
            mqtt.controller.thread.join(timeout=3)
            for server in servers:
                server.shutdown()
            mqtt.client.disconnect()
            mqtt.client.loop_stop()


def main():
    try:
        serve()
        return 0
    except Exception:
        log("farbspiel: startup failed; check service configuration")
        return 1


if __name__ == "__main__":
    sys.exit(main())
