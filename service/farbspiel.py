#!/usr/bin/env python3
"""LAN colour controller. No device discovery, automatic start, or shell parsing."""

import base64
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DEFAULTS = dict(program="rainbow", round=48, brightness=80, offset=0, duration=120, end="warm")
PROGRAMS = [
    dict(id="rainbow", kind="ring", hues=[0, 360], saturation=100),
    dict(id="sunset", kind="swing", hues=[330, 405], saturation=100),
    dict(id="sea", kind="swing", hues=[160, 265], saturation=100),
    dict(id="party", kind="steps", hues=[0, 35, 120, 190, 280, 320], saturation=100),
]
TOPICS = {lamp: "z2m/ez/light/ensis-" + lamp for lamp in ("up", "down")}
COLOUR_KEYS = frozenset(("color", "color_temp", "color_xy", "hue", "saturation", "effect",
                         "scene_recall", "color_temp_step", "color_temp_move", "hue_step", "hue_move"))
LOOKS = {"warm": dict(state="ON", brightness=200, color_temp=427, transition=2),
         "off": dict(state="OFF", transition=2)}
ADDRESSES = ("127.0.0.1", "192.0.2.10", "100.64.0.77")
ALLOWED_HOSTS = frozenset(host + suffix
                          for host in (*ADDRESSES, "localhost", "lights-host", "lights.home.arpa")
                          for suffix in ("", ":8766"))
NETWORKS = tuple(map(ipaddress.ip_network,
                     ("127.0.0.0/8", "::1/128", "192.0.2.0/24", "100.64.0.0/10")))


def log(message):
    # Call sites use literals only; never interpolate payloads or exceptions.
    print(message, file=sys.stderr, flush=True)


def valid_settings(value):
    if not isinstance(value, dict) or value.keys() - DEFAULTS.keys():
        return False
    for key, item in value.items():
        if key in ("round", "brightness", "offset", "duration"):
            if type(item) is not int:
                return False
            if key == "round" and not 8 <= item <= 300:
                return False
            if key == "brightness" and not 5 <= item <= 100:
                return False
            if key == "offset" and item not in (0, 90, 180):
                return False
            if key == "duration" and item not in (0, 15, 30, 60, 120, 180):
                return False
        elif type(item) is not str or item not in (
                ("rainbow", "sunset", "sea", "party") if key == "program" else LOOKS):
            return False
    return True


def interval(settings):
    seconds = settings["round"] / (6 if settings["program"] == "party" else 24)
    return max(1.0, seconds) if settings["program"] == "party" else min(4.0, max(1.0, seconds))


def colour(program, phase):
    u = phase % 1
    if program == "rainbow":
        return 360 * u
    if program == "party":
        return PROGRAMS[3]["hues"][math.floor(round(u * 6, 10)) % 6]
    low, high = (330, 405) if program == "sunset" else (160, 265)
    return (low + (high - low) * (1 - abs(2 * u - 1))) % 360


def step_payloads(settings, phase):
    delay = interval(settings)
    party = settings["program"] == "party"
    target = phase + delay / settings["round"]
    slot = math.floor(round((phase % 1) * 6, 10)) % 6
    def hue(lamp):
        if party:
            shift = {0: 0, 90: 1, 180: 3}[settings["offset"]] if lamp == "down" else 0
            return PROGRAMS[3]["hues"][(slot + shift) % 6]
        return round(colour(settings["program"], target + (
            settings["offset"] / 360 if lamp == "down" else 0)), 1)
    return {lamp: dict(state="ON", brightness=max(1, round(settings["brightness"] * 254 / 100)),
                       color=dict(hue=hue(lamp), saturation=100),
                       transition=0.3 if party else delay)
            for lamp in TOPICS}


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


def credentials(text):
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
        host = values.get("MQTT_HOST", "127.0.0.1")
        if host != "localhost":
            address = ipaddress.ip_address(host)
            if not (address.is_loopback or address == ipaddress.ip_address("192.0.2.10")):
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
    def __init__(self, client, state_dir, clock=time, sleep=None):
        self.client, self.state_dir, self.clock = client, Path(state_dir), clock
        self.lock = threading.Lock()
        # Serialize foreign processing with each handoff, outside the state
        # lock. RLock also permits synchronous callbacks in injected clients.
        self.handoff = threading.RLock()
        self.wake = threading.Event()
        self.sleep = sleep or self.wake.wait
        self.settings = DEFAULTS.copy()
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
        self.lamps = dict.fromkeys(TOPICS, "unknown")
        self.thread = None
        self.dirty = False
        self.busy = False
        self._load()

    def _load(self):
        try:
            fd = os.open(self.state_dir / "settings.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd) as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError()
                text = stream.read(8193)
            if len(text) > 8192:
                raise ValueError()
            data = json.loads(text)
            settings, last = data["settings"], data["last_end"]
            if not valid_settings(settings) or settings.keys() != DEFAULTS.keys():
                raise ValueError()
            if last is not None and not (
                    isinstance(last, dict) and last.keys() == {"at", "reason", "look"}
                    and type(last["at"]) in (int, float) and math.isfinite(last["at"])
                    and last["reason"] in ("user", "timer", "foreign", "shutdown")
                    and last["look"] in ("warm", "off", "none")):
                raise ValueError()
            self.settings, self.last_end = settings, last
        except FileNotFoundError:
            pass
        except Exception:
            log("farbspiel: saved state invalid; using defaults")

    def _save(self):
        # Only the worker writes. Changes made during fsync stay dirty for its
        # next pass; HTTP and MQTT never wait for disk while holding a lock.
        with self.lock:
            if not self.dirty:
                return
            data = dict(settings=self.settings.copy(), last_end=self.last_end)
            self.dirty = False
        temporary = None
        try:
            destination = self.state_dir / "settings.json"
            if destination.is_symlink():
                raise ValueError()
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
        return dict(running=self.running, started_at=self.started_at,
                    ends_at=(self.started_at + self.settings["duration"] * 60
                             if self.running and self.settings["duration"] else None),
                    server_time=self.clock.time(), last_end=self.last_end,
                    settings=self.settings.copy(), now=dict(phase=self.phase, interval=interval(self.settings),
                                                           sent=self.sent.copy() if self.sent is not None else None),
                    lamps=self.lamps.copy(), mqtt="connected" if self.connected else "disconnected",
                    programs=PROGRAMS)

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
        self.next_step = now
        if self.settings["program"] == "party":
            earliest = max(now, self.last_step + 1)
            position = round(self.phase * 6, 10)
            slot = self.settings["round"] / 6
            boundary = now + (math.ceil(position) - position) * slot
            if boundary + 1e-9 < earliest:
                boundary += slot
            # An extra settings step must leave the next slot its full floor.
            self.next_step = earliest if boundary - earliest + 1e-9 >= 1 else boundary

    def configure(self, changes, operation=None):
        with self.lock:
            self._operation(operation, "settings")
            if not valid_settings(changes):
                raise ValueError()
            now = self.clock.monotonic()
            self._advance(now)
            self.settings.update(changes)
            if self.running:
                self.end_mono = (self.started_mono + self.settings["duration"] * 60
                                 if self.settings["duration"] else None)
                if "duration" in changes and self.end_mono is not None:
                    self.end_mono = max(now, self.end_mono)
                self._timer(now)
            self._request_step(now)
            self.dirty = True
            result = self._status()
        self.wake.set()
        return result

    def start(self, operation=None, value=None):
        with self.lock:
            self._operation(operation, "play")
            if value:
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
            if type(look) is not str or look not in LOOKS:
                raise ValueError()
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
        with self.lock:
            now = self.clock.monotonic()
            self._advance(now)
            self._timer(now)
            if not self.connected or (self.busy and not self.closing):
                return
            payloads = {}
            pending = None
            step = False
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
                step_settings = {key: self.settings[key] for key in ("program", "round", "brightness", "offset")}
                payloads = step_payloads(step_settings, self.phase)
                step = True
                delay = interval(self.settings)
                if self.settings["program"] == "party":
                    # Snap only numerical noise at a boundary, so an exact
                    # slot neither repeats nor gets postponed by the floor.
                    position = round(self.phase * 6, 10)
                    delay = (math.floor(position) + 1 - position) * self.settings["round"] / 6
                self.next_step = now + delay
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
                        if pending is not None and pending["look"] == "warm":
                            self.last_warm = self.clock.monotonic()
                    handed = True
                    try:
                        receipt = self.client.publish(TOPICS[lamp] + "/set", json.dumps(payload), qos=0, retain=False)
                        if receipt.rc == 0:
                            with self.lock:
                                if generation == self.generation and self.connected:
                                    self.receipts.append(receipt)
                                    if step:
                                        sent[lamp] = payload["color"]["hue"]
                        else:
                            failed = True
                    except Exception:
                        failed = True
                        log("farbspiel: MQTT publish failed")
                    if failed:
                        break
            if step:
                with self.lock:
                    if generation == self.generation and sent.keys() == TOPICS.keys():
                        self.sent = dict(sent, **step_settings)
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
                    if self.pending is not None:
                        due.append(max(self.pending["due"], self.last_look + 1))
                    if self.foreign is not None:
                        due.append(self.foreign["due"])
                    if self.running:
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
    def __init__(self, auth, controller_factory, mqtt_module=None):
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
        self.client.connect_async(auth[0], port=1883, keepalive=30, clean_start=True)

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
                self.reply(controller.stop(value["look"] if value.keys() == {"look"} else None, operation))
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
    page, csp = load_page()
    scene, scene_etag = load_scene()
    auth = credentials(Path("/run/credentials/farbspiel.service/mqtt").read_text())
    addresses = os.environ.get("FARBSPIEL_LISTEN_ADDRESSES", ",".join(ADDRESSES)).split(",")
    if tuple(addresses) != ADDRESSES or os.environ.get("FARBSPIEL_PORT", "8766") != "8766":
        raise ValueError()
    state_dir = Path("/var/lib/farbspiel")
    mqtt = MQTT(auth, lambda client: Controller(client, state_dir))
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *args: stop.set())
    with ExitStack() as stack:
        servers = [stack.enter_context(Server((address, 8766), Handler)) for address in addresses]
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
