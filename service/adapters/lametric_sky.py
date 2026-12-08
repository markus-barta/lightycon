"""Direct SKY, API 2.3.0; no discovery or implicit transport activation.

API facts: LaMetric's reference-docs/{device-authorization,device-display,
device-state,device-stream}. HTTPS/4343 only, Basic dev, owner-provisioned file.
TOFU authenticates continuity, not initial device identity: commission privately.
Canvas RGB888 is row-major, top-left first: VERIFY AT COMMISSIONING. Physical
tiles and native effects are unverified and are never invented.

Approximate off (contract A8) is stop OUR stream, manual minimum, then readback.
It is not screen power-off. A later Start/default restores the saved mode/value
only while the observed minimum is still ours. Display validation gates on_off.

Interface v2 returns DispatchResult; private DispatchOutcome retains transport
abort evidence. The controller supplies the original DispatchContext, shares one
SkyBudget per physical controller, and calls epoch reconciliation asynchronously.
refresh is scheduler-only; getters perform no I/O. Stop cancels before any wait.
Construction reads private recovery metadata; defer construction until the
registry's validation/size activation gate. Importing performs no I/O.

Evidence matrix: display PUT -> authenticated manual brightness/mode/range AND
stream status; stream start/stop -> authenticated stream status/canvas AND display.
Neither response completion nor status proves absence of delayed firmware work.
After D=30s, verified abortive closure and S=5s (an operational ASSUMPTION, not
an ordering proof), fresh complete reads may clear by relaxation, epoch checked.
Suspicions start A9's persisted, bounded exponential wait; unchanged observations
never repeat an incident. The scheduler's end_foreign callback records the
existing foreign/none playback end, while cancel invalidates queued output.
recovery_log receives only bounded code/light/k/epoch entries, also journaled.
Stream intent/session is private and durable BEFORE start transmission. Recovery
may stop that owned stream after the close/window/observation guards, then wait
and observe again. Receiving with no durable ownership is foreign, never stopped.
Restart is the close origin for an unretired write (sockets default to RST).
Recovery corruption fails closed for one window, then rebuilds from observation;
it never discards the separate certificate pin. Private re-pair: stop the service,
verify the device identity, construct once with reset_pin=True, validate health,
then remove that flag. A durable latch consumes each reset until a construction
with reset_pin=False rearms it; leaving True cannot clear a new pin on restart.
This clears only the pin, never the recovery journal. Auto-mode readback verifies
the mode, since firmware may report ambient-adjusted rather than stored brightness.
Status cannot prove pixel delivery or distinguish an undetectable second client;
installed-firmware ownership and approximate-off remain commissioning gates.

UDP frames are fire-and-forget handoffs. A lost datagram does not create state
mutation uncertainty; start/stop/display PUTs do. There are no frame retries,
catch-up bursts, reconnect replay, redirects, proxies, or automatic resume.
"""

from __future__ import annotations

import base64
import colorsys
import fcntl
from collections import deque
from contextlib import contextmanager
from functools import wraps
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
import hashlib
import hmac
import http.client
import ipaddress
import json
import math
import os
import re
import select
import socket
import ssl
import stat
import struct
import threading
import time

from .base import (
    Adapter, AdapterConfig, AdapterError, AdapterSnapshot, Capabilities, ColourFrame, ConnectionTruth,
    DispatchContext, DispatchRecord, DispatchResult, QuarantineState, ReconciliationSnapshot,
    Effects, Layout, LayoutCache, MAX_FRAME_SAMPLES, MAX_LAYOUT_POINTS,
    MAX_RAW_BYTES, Moment, PairingReply, PlaySettings, PrivateStateError, RouteObservation, Sample,
    Support, capabilities, check_private_json_depth, connection_truth, fresh, public_times, require_fits, revision,
)

REQUEST_SECONDS = 3.0
RESPONSE_SECONDS = .25
DRAIN_SECONDS = 30.0
SKY_SETTLE_SECONDS = 5.0
MONITOR_SECONDS = 600.0
BACKOFF_RESET_SECONDS = 86400.0
MAX_MONITORS = 128  # covers 600 s at the normal five-second minimum window
MAX_RECOVERY_JOURNAL = 16
MAX_PRIVATE_STATE_BYTES = 32768
START_BODY = {"canvas": {"render_mode": "pixel", "fill_type": "scale",
                         "post_process": {"type": "none"}}}
_PATHS = frozenset(("/api/v2/device", "/api/v2/device/display",
                    "/api/v2/device/stream", "/api/v2/device/stream/start",
                    "/api/v2/device/stream/stop"))
WARNING_CODES = frozenset(("unknown-warning", "transport-failed", "observation-skipped",
                           "abort-unverified", "cleared-by-relaxation",
                           "suspected-late-write", "ownership-lost"))


def warning_code(value):
    # No vendor warning has reviewed non-fatal semantics for this API version.
    return value if isinstance(value, str) and value in WARNING_CODES else "unknown-warning"


def system_clock():
    return Moment(time.time(), time.monotonic())


def _decode_json(data):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError()
            result[key] = value
        return result

    def constant(_):
        raise ValueError()

    return json.loads(data, object_pairs_hook=pairs, parse_constant=constant)


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def _number(value, low, high):
    return type(value) in (int, float) and math.isfinite(value) and low <= value <= high


def _colour(value):
    return (isinstance(value, dict) and
            (value.keys() == {"ct"} and _integer(value["ct"], 153, 500) or
             value.keys() == {"hue", "sat"} and _number(value["hue"], 0, 359.9)
             and _number(value["sat"], 0, 100)
             and round(value["hue"], 1) == value["hue"]
             and round(value["sat"], 4) == value["sat"]))


def _settings(value):
    if (not isinstance(value, PlaySettings) or not isinstance(value.program, str)
            or re.fullmatch(r"[a-z0-9-]{1,24}", value.program) is None
            or not _integer(value.brightness, 1, 100) or not _integer(value.round, 2, 3600)
            or not _integer(value.offset, 0, 359) or not _integer(value.transition, 0, 100)
            or value.plays not in ("loop", "pingpong")
            or value.direction not in ("forward", "reverse")):
        raise AdapterError("bad-request")


def rgb888(colour, brightness):
    """Inherited xy-srgb-d65-v1 CT approximation; HS uses the same sRGB space.

    No curve evaluation here. Input is already the engine's normalized colour;
    brightness is scaled once, on these RGB bytes (display is never a dimmer).
    """
    if not _colour(colour) or not _number(brightness, 0, 100):
        raise AdapterError("bad-request")
    if "hue" in colour:
        rgb = colorsys.hsv_to_rgb(colour["hue"] / 360, colour["sat"] / 100, 1)
    else:
        t = 1000000 / colour["ct"]
        x = (-.2661239e9/t**3 - .2343580e6/t**2 + .8776956e3/t + .179910 if t <= 4000 else
             -3.0258469e9/t**3 + 2.1070379e6/t**2 + .2226347e3/t + .240390)
        y = (-1.1063814*x**3 - 1.34811020*x**2 + 2.18555832*x - .20219683 if t <= 2222 else
             -.9549476*x**3 - 1.37418593*x**2 + 2.09137015*x - .16748867 if t <= 4000 else
             3.0817580*x**3 - 5.87338670*x**2 + 3.75112997*x - .37001483)
        xyz = (x/y, 1, (1-x-y)/y)
        linear = [max(0, sum(a*b for a, b in zip(row, xyz))) for row in (
            (3.2404548360214087, -1.5371388501025751, -.4985315468684809),
            (-.9692663898756537, 1.876010928842491, .04155608234667354),
            (.05564341960421366, -.20402585426769815, 1.0572251624579287))]
        scale = max(1, *linear)
        rgb = [12.92*(c/scale) if c/scale <= .0031308 else
               1.055*(c/scale)**(1/2.4)-.055 for c in linear]
    return bytes(round(max(0, min(1, c)) * 255 * brightness / 100) for c in rgb)


def lmsp_packet(session, width, height, data):
    if (not isinstance(session, str) or re.fullmatch(r"[0-9a-fA-F]{32}", session) is None
            or not _integer(width, 1, 4096) or not _integer(height, 1, 4096)
            or width * height > 4096 or not isinstance(data, bytes)
            or len(data) != width * height * 3):
        raise AdapterError("bad-request")
    # magic/version/session, RAW/reserved/count/reserved, x/y/w/h/length.
    return struct.pack("<4sH16sBBBBHHHHH", b"lmsp", 1, bytes.fromhex(session),
                       0, 0, 1, 0, 0, 0, width, height, len(data)) + data


@dataclass(frozen=True)
class AbortEvidence:
    verified: bool = False
    fallback_close: bool = False
    wrappers_closed: bool = False
    descriptor_closed: bool = False
    linger_zero: bool = False


@dataclass(frozen=True)
class DispatchOutcome:
    classification: str  # not sent / accepted / definitely rejected / known partial result / uncertain
    cancelled: bool = False
    error: str | None = None
    late: bool = False
    abort: AbortEvidence = field(default_factory=AbortEvidence)


@dataclass(frozen=True)
class BatchOutcome:
    classification: str = "not sent"
    components: tuple[DispatchOutcome, ...] = ()


@dataclass(frozen=True)
class SkyIntent:
    generation: int


def _batch_outcome(components):
    classes = [item.classification for item in components]
    kind = ("uncertain" if "uncertain" in classes else
            "accepted" if classes and all(c == "accepted" for c in classes) else
            "known partial result" if "accepted" in classes else
            classes[-1] if classes else "not sent")
    return BatchOutcome(kind, tuple(components))


_OUTCOMES = {"not sent": "not-sent", "accepted": "accepted",
             "definitely rejected": "definitely-rejected",
             "known partial result": "known-partial", "uncertain": "uncertain"}


def _mutation(*, passive=False, stopping=False):
    """One receipt and per-call accounting, independent of diagnostic side channels."""
    def decorate(function):
        @wraps(function)
        def call(self, *args, context=None, **kwargs):
            previous = getattr(self._calls, "active", None)
            operation = dict(context=context, components=[], generation=self._generation,
                             cancelled=False, complete=False, previous_frame=self._frame,
                             published_frame=None, quarantine_epoch=None)
            self._calls.active = operation
            value, error = None, None
            try:
                if not passive:
                    self._listed()
                if stopping or function.__name__ == "set_power" and kwargs.get("stop") is True:
                    self._stop_local(end_run=True)
                    operation["cancelled"] = True
                self._check_context(context)
                value = function(self, *args, context=context, **kwargs)
                self._check_context(context)
            except AdapterError as failure:
                error = failure.word
                if error == "persistence-failed":
                    try:
                        self._storage_recovery()
                    except Exception:
                        pass
                    error = "internal"
            except Exception:
                error = "internal"
            try:
                return self._dispatch_result(operation, error=error, value=value)
            finally:
                self._calls.active = previous
        return call
    return decorate


class _Secret:
    def __init__(self, value):
        self.__value = value

    def __repr__(self):
        return "<owner secret>"

    def authorization(self):
        return b"Basic " + base64.b64encode(b"dev:" + self.__value)


def _private_read(path, maximum, *, missing=False, dir_fd=None, content=False):
    """No-follow/nonblocking before inspection: FIFOs must never hang a worker."""
    fd = None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_uid != os.getuid() or info.st_nlink != 1):
            raise ValueError()
        if info.st_size > maximum:
            raise PrivateStateError() if content else ValueError()
        data = os.read(fd, maximum + 1)
        if len(data) > maximum:
            raise PrivateStateError() if content else ValueError()
        return data
    except FileNotFoundError:
        if missing:
            return None
        raise ValueError() from None
    except (OSError, ValueError):
        raise ValueError() from None
    finally:
        if fd is not None:
            os.close(fd)


class OwnerKeyFile:
    def __init__(self, path):
        self._path = os.fspath(path)

    def __repr__(self):
        return "<owner key file>"

    def read(self):
        try:
            value = _private_read(self._path, 4096)
            if value.endswith(b"\n"):
                value = value[:-1]
            if not value or any(c < 33 or c > 126 for c in value):
                raise ValueError()
            return _Secret(value)
        except ValueError:
            raise AdapterError("needs-secret") from None


class PrivateState:
    """One fixed private filename, atomic file+directory fsync, no public data.

    Invalid bytes can be rebuilt after a guarded recovery cycle; unsafe file or
    directory metadata can never be replaced. The disk mutex is not a cache lock.
    """
    filename = "sky-state.json"

    def __init__(self, directory):
        self._directory = os.fspath(directory)
        self._lock = threading.RLock()
        self.trusted = True
        self.preserve_unreadable = False
        self.needs_repair = False
        self.legacy_pin = None
        self.data = {"version": 2, "owned": None, "pending": None, "saved": None,
                     "monitor": [], "recovery": {"k": 0, "last_suspicion": None,
                                                  "epoch": 0, "journal": []}}
        try:
            fd = self._dirfd()
            try:
                raw = _private_read(self.filename, MAX_PRIVATE_STATE_BYTES, missing=True, dir_fd=fd)
            finally:
                os.close(fd)
            if raw is not None:
                check_private_json_depth(raw)
                candidate = _decode_json(raw)
                if isinstance(candidate, dict) and candidate.get("version") in (1, 2):
                    # Preserve future fields even for standalone users that
                    # normally rebuild malformed recovery after observation.
                    legacy = candidate["version"] == 1
                    shapes = [(candidate, {"version", "pending", "saved", "monitor", "recovery",
                                           "pin" if legacy else "owned"})]
                    if not legacy:
                        shapes.extend((candidate.get(k), keys) for k, keys in (
                            ("owned", {"dispatch", "session_id", "port"}),
                            ("saved", {"brightness", "brightness_mode"})))
                    pending = candidate.get("pending")
                    shapes.append((pending, {"target", "aborted", "dispatch", "watch"}))
                    targets = [pending.get("target")] if isinstance(pending, dict) else []
                    for monitor in candidate.get("monitor", []) if isinstance(candidate.get("monitor"), list) else []:
                        shapes.append((monitor, {"target", "dispatch", "baseline", "consumed"}))
                        if isinstance(monitor, dict):
                            targets.append(monitor.get("target"))
                    shapes.extend((target, {"status", "brightness", "brightness_mode"}) for target in targets)
                    recovery = candidate.get("recovery")
                    shapes.append((recovery, {"k", "last_suspicion", "epoch", "journal"}))
                    if isinstance(recovery, dict) and isinstance(recovery.get("journal"), list):
                        shapes.extend((event, {"code", "light", "k", "epoch"}) for event in recovery["journal"])
                    if any(isinstance(record, dict) and record.keys() - keys for record, keys in shapes):
                        self.preserve_unreadable = True
                        raise ValueError()
                if isinstance(candidate, dict) and candidate.get("version") == 1:
                    # Preserve continuity when separating the old combined file.
                    if candidate.keys() != {"version", "pin", "pending", "saved", "monitor", "recovery"}:
                        raise ValueError()
                    legacy_pin = candidate.get("pin")
                    if legacy_pin is not None and (not isinstance(legacy_pin, str) or
                            re.fullmatch(r"[0-9a-f]{64}", legacy_pin) is None):
                        raise ValueError()
                    candidate = dict(candidate)
                    candidate.pop("pin")
                    candidate.update(version=2, owned=None)
                    if candidate.get("saved") is not None:
                        candidate["saved"] = dict(brightness=candidate["saved"], brightness_mode="manual")
                    self.legacy_pin = legacy_pin
                if (not isinstance(candidate, dict) or candidate.keys() != self.data.keys()
                        or not _integer(candidate["version"], 2, 2)
                        or candidate["owned"] is not None and not _valid_owned(candidate["owned"])
                        or candidate["saved"] is not None and not _valid_display_target(candidate["saved"])
                        or not _valid_recovery(candidate["recovery"])
                        or not isinstance(candidate["monitor"], list)
                        or len(candidate["monitor"]) > MAX_MONITORS
                        or not all(_valid_monitor(item) for item in candidate["monitor"])
                        or candidate["pending"] is not None and not _valid_pending(candidate["pending"])):
                    raise ValueError()
                self.data = candidate
        except (OSError, ValueError, TypeError, RecursionError):
            self.trusted = False

    def _dirfd(self):
        fd = os.open(self._directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            os.close(fd)
            raise ValueError()
        return fd

    def update(self, *, expected_dispatch=None, expected_epoch=None, **changes):
        with self._lock:
            if not self.trusted:
                raise AdapterError("persistence-failed")
            if expected_dispatch is not None and (self.data["pending"] is None or
                    self.data["pending"]["dispatch"] != expected_dispatch):
                return False
            if expected_epoch is not None and self.data["recovery"]["epoch"] != expected_epoch:
                return False
            candidate = dict(self.data, **changes)
            directory = temporary = None
            name = "sky-state-" + os.urandom(8).hex()
            try:
                directory = self._dirfd()
                # Refuse an unexpected destination, including a symlink.
                try:
                    info = os.stat(self.filename, dir_fd=directory, follow_symlinks=False)
                    if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                            or info.st_uid != os.getuid() or info.st_nlink != 1):
                        raise ValueError()
                except FileNotFoundError:
                    pass
                temporary = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                    0o600, dir_fd=directory)
                os.fchmod(temporary, 0o600)
                data = json.dumps(candidate, separators=(",", ":"), allow_nan=False).encode()
                if len(data) > MAX_PRIVATE_STATE_BYTES:
                    raise ValueError()
                with os.fdopen(temporary, "wb", closefd=False) as out:
                    out.write(data)
                    out.flush()
                    os.fsync(temporary)
                os.close(temporary)
                temporary = None
                os.replace(name, self.filename, src_dir_fd=directory, dst_dir_fd=directory)
                os.fsync(directory)
                self.data = candidate
                self.needs_repair = False
                return True
            except (OSError, ValueError, TypeError):
                # The candidate may already be on disk. Retain the conservative
                # journal/ownership in memory and retry durability in recovery.
                self.data = candidate
                self.needs_repair = True
                raise AdapterError("persistence-failed") from None
            finally:
                if temporary is not None:
                    os.close(temporary)
                if directory is not None:
                    # Delete only this transaction's own exclusive temporary file.
                    try:
                        os.unlink(name, dir_fd=directory)
                    except OSError:
                        pass
                    os.close(directory)

    def rebuild(self):
        with self._lock:
            if self.preserve_unreadable and not self.trusted:
                raise AdapterError("persistence-failed")
            self.trusted = True
            try:
                self.update()
            except AdapterError:
                self.trusted = False
                raise


class PrivatePin(PrivateState):
    """Independent TOFU continuity; recovery repair never changes this file."""
    filename = "sky-pin.json"

    def __init__(self, directory):
        self._directory = os.fspath(directory)
        self._lock = threading.RLock()
        self.trusted, self.needs_repair = True, False
        self.content_unreadable = False
        self.data = {"version": 1, "pin": None, "reset_consumed": False}
        try:
            fd = self._dirfd()
            try:
                raw = _private_read(self.filename, 1024, missing=True, dir_fd=fd)
            finally:
                os.close(fd)
            if raw is not None:
                try:
                    check_private_json_depth(raw)
                    value = _decode_json(raw)
                    if isinstance(value, dict) and value.keys() == {"version", "pin"}:
                        value = dict(value, reset_consumed=False)
                    if (not isinstance(value, dict) or value.keys() != self.data.keys()
                            or not _integer(value["version"], 1, 1)
                            or type(value["reset_consumed"]) is not bool
                            or value["pin"] is not None and (not isinstance(value["pin"], str)
                            or re.fullmatch(r"[0-9a-f]{64}", value["pin"]) is None)):
                        raise ValueError()
                    self.data = value
                except (ValueError, TypeError, RecursionError):
                    self.content_unreadable = True
                    raise
        except (OSError, ValueError, TypeError, RecursionError):
            self.trusted = False


def _valid_display_target(value):
    return (isinstance(value, dict) and value.keys() == {"brightness", "brightness_mode"}
            and _integer(value["brightness"], 0, 100)
            and value["brightness_mode"] in ("manual", "auto"))


def _display_matches(display, target):
    # Auto brightness may be the ambient-adjusted value rather than the stored
    # setpoint. Only manual mode has an exact, observable brightness target.
    return (display["brightness_mode"] == target["brightness_mode"]
            and (target["brightness_mode"] == "auto"
                 or display["brightness"] == target["brightness"]))


def _valid_owned(value):
    return (isinstance(value, dict) and value.keys() == {"dispatch", "session_id", "port"}
            and isinstance(value["dispatch"], str)
            and re.fullmatch(r"[0-9a-f]{32}", value["dispatch"]) is not None
            and (value["session_id"] is None and value["port"] is None
                 or isinstance(value["session_id"], str)
                 and re.fullmatch(r"[0-9a-fA-F]{32}", value["session_id"]) is not None
                 and _integer(value["port"], 1, 65535)))


def _valid_pending(value):
    return (isinstance(value, dict) and value.keys() == {"target", "aborted", "dispatch", "watch"}
            and type(value["aborted"]) is bool and isinstance(value["dispatch"], str)
            and type(value["watch"]) is bool
            and re.fullmatch(r"[0-9a-f]{32}", value["dispatch"]) is not None
            and _valid_target(value["target"]))


def _valid_target(value):
    # Journal/control targets use only internal words; standby is device input.
    return (isinstance(value, dict) and
            (value.keys() == {"status"} and value["status"] in ("stopped", "receiving")
             or _valid_display_target(value)))


def _valid_monitor(value):
    return (isinstance(value, dict)
            and value.keys() == {"target", "dispatch", "baseline", "consumed"}
            and _valid_target(value["target"])
            and isinstance(value["dispatch"], str)
            and re.fullmatch(r"[0-9a-f]{32}", value["dispatch"]) is not None
            and type(value["baseline"]) is bool and type(value["consumed"]) is bool)


def _valid_recovery(value):
    return (isinstance(value, dict) and value.keys() == {"k", "last_suspicion", "epoch", "journal"}
            and _integer(value["k"], 0, 2**63 - 1)
            and (value["last_suspicion"] is None and value["k"] == 0
                 or _number(value["last_suspicion"], 0, 1e15))
            and _integer(value["epoch"], 0, 2**63 - 1)
            and isinstance(value["journal"], list) and len(value["journal"]) <= MAX_RECOVERY_JOURNAL
            and all(isinstance(item, dict) and item.keys() == {"code", "light", "k", "epoch"}
                    and item["code"] == "suspected-late-write"
                    and isinstance(item["light"], str) and re.fullmatch(r"[a-z0-9-]{1,24}", item["light"])
                    and _integer(item["k"], 1, 2**63 - 1)
                    and _integer(item["epoch"], 1, 2**63 - 1)
                    for item in value["journal"]))


def recovery_window(k, settle=None):
    """A9 caps only the exponential increase, never the underlying allowance."""
    settle = SKY_SETTLE_SECONDS if settle is None else settle
    if settle >= MONITOR_SECONDS:
        return settle
    exponent = min(k, math.ceil(math.log2(MONITOR_SECONDS / settle)))
    return max(settle, min(2**exponent * settle, MONITOR_SECONDS))


class SkyBudget:
    """Share per physical controller. Capacity one, no burst; draining holds it.

    Reserve one HTTP slot per ten seconds for due observations: a writer cannot
    pass that point until a scheduler read is admitted. A skipped read stays due.
    Waiting and network I/O never hold a controller/cache mutex.
    """
    def __init__(self, clock=system_clock, sleep=time.sleep):
        self.clock, self.sleep = clock, sleep
        self._permit = threading.Lock()
        self._timing = threading.Lock()
        self._next_http = self._next_udp = 0.0
        self._last_observation = clock().mono
        self._backoff_until = 0.0
        self._failures = 0

    def acquire(self, deadline, current, *, observation=False):
        while current():
            now = self.clock().mono
            if now + RESPONSE_SECONDS >= deadline:
                return False
            acquired = (self._permit.acquire(blocking=False) if observation else
                        self._permit.acquire(timeout=min(.02, max(0, deadline - now - RESPONSE_SECONDS))))
            if observation and not acquired:
                return False  # a local read skip stays due; never waits behind a drain
            if acquired:
                with self._timing:
                    due = max(self._next_http, self._backoff_until)
                    reserved = not observation and now - self._last_observation >= 10
                if not reserved and due <= now and current():
                    with self._timing:
                        self._next_http = now + 1
                        if observation:
                            self._last_observation = now
                    return True
                self._permit.release()
            # Cooperative short wait permits Stop/generation supersession.
            self.sleep(min(.02, max(0, deadline - self.clock().mono)))
        return False

    def release(self):
        self._permit.release()

    def result(self, ok, retry_after=None):
        with self._timing:
            if ok:
                self._failures = 0
            else:
                self._failures += 1
                delay = min(30, 2 ** min(5, self._failures - 1))
                if _number(retry_after, 0, 60):
                    delay = retry_after
                self._backoff_until = self.clock().mono + delay

    def datagram(self):
        with self._timing:
            now = self.clock().mono
            if now + 1e-10 < self._next_udp:
                return False
            self._next_udp = now + .1
            return True

    def fits(self, count, deadline):
        if deadline is None:
            return True
        with self._timing:
            first = max(self.clock().mono, self._next_http, self._backoff_until)
            return first + count - 1 + RESPONSE_SECONDS <= deadline


@dataclass(frozen=True)
class Reply:
    status: int
    body: object = field(default=None, repr=False)
    fingerprint: str | None = field(default=None, repr=False)
    retry_after: float | None = None


class Exchange:
    """Socket lifetime belongs to the request thread; abort never races close.

    No HTTP file wrapper survives finally. SHUT_RD wakes both current and future
    recv/poll, unlike closing a descriptor beneath a timeout-mode recv on macOS.
    """
    def __init__(self):
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.received = threading.Event()
        self.aborted = False
        self.transmitted = False
        self.wire = self.response = self.response_file = None
        self.linger_zero = False
        self.evidence = AbortEvidence()
        self.reply = None
        self.error = None
        self.worker_id = None
        self.permitted = lambda: True
        self.connect_timeout = lambda: REQUEST_SECONDS - RESPONSE_SECONDS

    def attach(self, wire):
        with self.lock:
            self.wire = wire
            wire.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            if self.aborted:
                raise OSError()

    def close(self, *, fallback=False, completed=False):
        with self.lock:
            if self.wire is not None and self.wire.fileno() != -1:
                try:
                    # Preserve crash RST until the completed exchange's final
                    # close. An abort which wins this mutex keeps zero linger.
                    if completed and not self.aborted:
                        self.wire.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                             struct.pack("ii", 0, 0))
                    self.linger_zero = struct.unpack("ii", self.wire.getsockopt(
                        socket.SOL_SOCKET, socket.SO_LINGER, struct.calcsize("ii"))) == (1, 0)
                except OSError:
                    self.linger_zero = False
            try:
                if self.response is not None:
                    self.response.close()
            except OSError:
                pass
            finally:
                if self.wire is not None:
                    try:
                        self.wire.close()
                    except OSError:
                        pass
            closed = self.wire is None or self.wire.fileno() == -1
            wrappers = ((self.response is None or self.response.isclosed())
                        and (self.response_file is None or self.response_file.closed))
            self.evidence = AbortEvidence(closed and wrappers and self.linger_zero,
                                          fallback or self.evidence.fallback_close,
                                          wrappers, closed, self.linger_zero)

    def abort(self):
        with self.lock:
            self.aborted = True
            if self.wire is not None:
                try:
                    # SSLSocket.shutdown mutates TLS state while another thread
                    # may be reading it. Wake reads at the raw TCP layer only;
                    # finally closes with zero linger, without TLS close_notify.
                    if isinstance(self.wire, socket.socket):
                        socket.socket.shutdown(self.wire, socket.SHUT_RD)
                    else:
                        self.wire.shutdown(socket.SHUT_RD)
                except OSError:
                    pass
        if threading.get_ident() == self.worker_id:
            self.close()
        elif not self.done.wait(.75):
            self.close(fallback=True)
        return self.evidence


class _BoundedFile:
    def __init__(self, stream):
        self._stream, self._remaining = stream, MAX_RAW_BYTES

    def _read(self, function, amount):
        count = self._remaining + 1 if amount < 0 else min(amount, self._remaining + 1)
        value = function(count)
        self._remaining -= len(value)
        if self._remaining < 0:
            raise ValueError()
        return value

    def read(self, amount=-1):
        return self._read(self._stream.read, amount)

    def readline(self, amount=-1):
        return self._read(self._stream.readline, amount)

    def read1(self, amount=-1):
        return self._read(self._stream.read1, amount)

    def readinto(self, buffer):
        view = memoryview(buffer).cast("B")
        value = self.read(len(view))
        view[:len(value)] = value
        return len(value)

    def peek(self, amount=-1):
        count = self._remaining + 1 if amount < 0 else min(amount, self._remaining + 1)
        value = self._stream.peek(count)[:self._remaining + 1]
        if len(value) > self._remaining:
            raise ValueError()
        return value  # peeking does not consume the byte allowance

    def fileno(self):
        return self._stream.fileno()

    def flush(self):
        self._stream.flush()

    @property
    def closed(self):
        return self._stream.closed

    def close(self):
        self._stream.close()


class _ResponseSocket:
    def __init__(self, wire):
        self._wire = wire

    def makefile(self, mode):
        return _BoundedFile(self._wire.makefile(mode))


class HTTPSTransport:
    """Direct numeric address; no URL parser, proxy, redirect, retry or pooling.

    Port overrides are restricted to loopback for the synthetic TLS fixture.
    Fingerprints are checked after TLS and BEFORE constructing/sending auth.
    """
    def __init__(self, address="127.0.0.1", *, port=4343):
        try:
            host = ipaddress.ip_address(address)
            if not _integer(port, 1, 65535) or port != 4343 and not host.is_loopback:
                raise ValueError()
        except ValueError:
            raise AdapterError("bad-request") from None
        self._host, self._port = str(host), port
        self._family = socket.AF_INET6 if host.version == 6 else socket.AF_INET

    def __repr__(self):
        return "<Sky HTTPS transport>"

    @staticmethod
    def _send_request(exchange, wire, request, timeout):
        # A blocking sendall outside the mutex can start after abort won it.
        # Only nonblocking writes hold the mutex; readiness waits leave abort
        # free to set its flag and wake the request thread. Every retry checks
        # both cancellation and the permit, including after a partial write.
        expires = time.monotonic() + timeout
        remaining = memoryview(request)
        wire.settimeout(0)
        try:
            while remaining:
                with exchange.lock:
                    if exchange.aborted or not exchange.permitted():
                        raise AdapterError("deadline-exceeded")
                    if time.monotonic() >= expires:
                        raise TimeoutError()
                    exchange.transmitted = True  # a failed send may be partial
                    try:
                        count = wire.send(remaining)
                    except ssl.SSLWantReadError:
                        readers, writers = [wire], []
                    except ssl.SSLWantWriteError:
                        readers, writers = [], [wire]
                    else:
                        if count <= 0:
                            raise OSError()
                        remaining = remaining[count:]
                        continue
                wait = min(.02, max(0, expires - time.monotonic()))
                select.select(readers, writers, [], wait)
        finally:
            wire.settimeout(timeout)

    def run(self, exchange, method, path, body, secret, pin, timeout):
        if path not in _PATHS or method not in ("GET", "PUT"):
            raise AdapterError("unsupported")
        raw = socket.socket(self._family, socket.SOCK_STREAM)
        exchange.attach(raw)
        # A TCP connect has transmitted no command and cannot use the write
        # drain allowance. Its own timeout must release the permit before the
        # request deadline: SHUT_RD cannot reliably wake an in-progress connect.
        raw.settimeout(min(timeout, exchange.connect_timeout()))
        raw.connect((self._host, self._port))
        raw.settimeout(timeout)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE  # replaced by explicit TOFU pin check below
        # SHUT_RD wakes the reader without emitting OpenSSL's fatal EOF alert.
        # Abort must put zero TLS bytes on the wire before the TCP RST.
        context.options |= ssl.OP_IGNORE_UNEXPECTED_EOF
        wire = context.wrap_socket(raw, server_hostname=None, do_handshake_on_connect=False)
        exchange.attach(wire)
        wire.do_handshake()
        fingerprint = hashlib.sha256(wire.getpeercert(binary_form=True)).hexdigest()
        if pin is not None and not hmac.compare_digest(fingerprint, pin):
            raise AdapterError("not-paired")
        payload = b"" if body is None else json.dumps(body, separators=(",", ":")).encode()
        host = ("[" + self._host + "]" if self._family == socket.AF_INET6 else self._host).encode()
        request = (method.encode() + b" " + path.encode() + b" HTTP/1.1\r\nHost: " + host
                   + b"\r\nAuthorization: " + secret.authorization()
                   + b"\r\nConnection: close\r\nContent-Type: application/json\r\nContent-Length: "
                   + str(len(payload)).encode() + b"\r\n\r\n" + payload)
        self._send_request(exchange, wire, request, timeout)
        response = http.client.HTTPResponse(_ResponseSocket(wire))
        exchange.response = response
        exchange.response_file = response.fp
        response.begin()
        if response.status in (401, 403):
            return Reply(response.status, None, fingerprint)
        length = response.getheader("Content-Length")
        if length is not None and (not length.isdecimal() or int(length) > MAX_RAW_BYTES):
            raise ValueError()
        data = response.read(MAX_RAW_BYTES + 1)
        if len(data) > MAX_RAW_BYTES or length is not None and len(data) != int(length):
            raise ValueError()
        try:
            value = _decode_json(data) if data else None
        except (ValueError, UnicodeError):
            value = None  # application validation will classify this safely
        retry = response.getheader("Retry-After")
        try:
            retry = float(retry) if retry is not None else None
        except ValueError:
            retry = None
        return Reply(response.status, value, fingerprint, retry)

    def send(self, port, packet):
        with socket.socket(self._family, socket.SOCK_DGRAM) as wire:
            return wire.sendto(packet, (self._host, port)) == len(packet)


def _display(value):
    try:
        limits = value["brightness_limit"] if "brightness_limit" in value else value["brightness_range"]
        low, high = limits["min"], limits["max"]
        # Reporting may include off/dimmed values below the writable minimum.
        reporting_range = value["brightness_range"] if "brightness_range" in value else limits
        report_low, report_high = reporting_range["min"], reporting_range["max"]
        if (not _integer(low, 0, 100) or not _integer(high, low, 100)
                or not _integer(report_low, 0, 100) or not _integer(report_high, report_low, 100)
                or not _integer(value["brightness"], report_low, report_high)
                or value["brightness_mode"] not in ("auto", "manual")):
            raise ValueError()
        return {"brightness": value["brightness"], "brightness_mode": value["brightness_mode"],
                "minimum": low, "maximum": high}
    except (KeyError, TypeError, AttributeError, ValueError):
        raise AdapterError("unsupported") from None


def _stream_status(value):
    # Recorded firmware assumption: standby is idle, equivalent to stopped.
    if value == "standby":
        return "stopped"
    if value in ("stopped", "receiving"):
        return value
    raise AdapterError("unsupported")


def _stream(value):
    try:
        # canvas.triangle and features are tolerated firmware metadata. Only
        # the bounded pixel canvas participates in layout and LMSP rendering.
        size = value["canvas"]["pixel"]["size"]
        width, height, port = size["width"], size["height"], value["port"]
        status = _stream_status(value["status"])
        if (value["protocol"] != "lmsp" or value["version"] != "1.0"
                or not _integer(width, 1, 4096) or not _integer(height, 1, 4096)
                or not _integer(port, 1, 65535)):
            raise ValueError()
        if width * height > 4096:
            raise AdapterError("layout-size-limit")
        return {"width": width, "height": height, "port": port, "status": status}
    except (KeyError, TypeError, ValueError):
        raise AdapterError("unsupported") from None


def _layout(stream, now, light):
    width, height = stream["width"], stream["height"]
    if width * height > MAX_LAYOUT_POINTS:
        raise AdapterError("layout-size-limit")
    aspect = round(width / height, 4)
    points = []
    for y in range(height):
        for x in range(width):
            px, py = round((x + .5)/width, 4), round((y + .5)/height, 4)
            position = (0 if px == .5 and py == .5 else
                        round(math.atan2((px-.5)*aspect, -(py-.5)) / (2*math.pi) % 1, 4) % 1)
            points.append(dict(id=f"pixel:{x}:{y}", x=px, y=py, position=position, placed="device"))
    points.sort(key=lambda p: (p["position"], *map(int, p["id"].split(":")[1:])))
    cache = LayoutCache(dict(type="lametric-sky", pixel=dict(width=width, height=height),
                             triangle=None, tiles=None, fidelity="canvas"),
                        dict(rule="clockwise-v1", coordinate_space="sky-pixel-canvas",
                             aspect=aspect, points=points), now)
    require_fits(cache.read(now).envelope(light))
    return cache


def _control_errors(function):
    @wraps(function)
    def call(self, *args, **kwargs):
        try:
            return function(self, *args, **kwargs)
        except AdapterError as error:
            if error.word != "persistence-failed":
                raise
            try:
                self._storage_recovery()
            except Exception:
                pass  # Recovery failures must also stay inside the contract.
        except Exception:
            pass  # Never expose a raw implementation/upstream exception.
        self.last_outcome = replace(self.last_outcome, error="internal")
        raise AdapterError("internal") from None
    return call


class _Operation:
    """One physical sequence; FIFO notifications run only between sequences.

    A notifying controller may synchronously enter a new sequence on the same
    thread. Other threads wait until its notifications finish. Pending Stops
    take precedence over scheduler reads and ordinary waiting writers.
    """
    def __init__(self):
        self._condition = threading.Condition()
        self._held = False
        self._priority_held = False
        self._stops = 0
        self._notifying = None
        self._notifications = deque()
        self._stop_wait = threading.local()

    def acquire(self, blocking=True, timeout=-1, *, priority=False):
        caller = threading.get_ident()
        if priority:
            remaining = max(0, self._stop_wait.deadline - time.monotonic())
            timeout = remaining if timeout < 0 else min(timeout, remaining)
        with self._condition:
            def available():
                return (not self._held and self._notifying in (None, caller)
                        and (priority or not self._stops or self._notifying == caller))
            if not blocking:
                if not available():
                    return False
            elif not self._condition.wait_for(available, None if timeout < 0 else timeout):
                return False
            self._held = True
            self._priority_held = priority
            return True

    def locked(self):
        with self._condition:
            return self._held

    def read_permitted(self):
        with self._condition:
            return not self._stops or self._priority_held

    def release(self):
        with self._condition:
            self._held = False
            self._priority_held = False
            notify = self._take_notifications()
            self._condition.notify_all()
        if notify:
            self._notify_pending()

    @contextmanager
    def prioritise_stop(self, timeout=REQUEST_SECONDS - RESPONSE_SECONDS):
        previous = getattr(self._stop_wait, "deadline", None)
        self._stop_wait.deadline = time.monotonic() + max(0, timeout)
        with self._condition:
            self._stops += 1
        try:
            yield
        finally:
            self._stop_wait.deadline = previous
            with self._condition:
                self._stops -= 1
                self._condition.notify_all()

    def notify(self, callback, *args):
        with self._condition:
            self._notifications.append((callback, args))
            notify = self._take_notifications()
        if notify:
            self._notify_pending()

    def _take_notifications(self):
        # Called under the condition: claim delivery before waking a waiter,
        # so a new operation cannot overtake the preceding end notification.
        if self._held or self._notifying is not None or not self._notifications:
            return False
        self._notifying = threading.get_ident()
        return True

    def _notify_pending(self):
        try:
            while True:
                with self._condition:
                    if not self._notifications:
                        self._notifying = None
                        self._condition.notify_all()
                        return
                    callback, args = self._notifications.popleft()
                callback(*args)
        except BaseException:
            with self._condition:
                self._notifying = None
                self._condition.notify_all()
            raise


def _stop_control(function):
    @wraps(function)
    def call(self, *args, **kwargs):
        self._listed()
        with self._operation.prioritise_stop(self._remaining()):
            operation = self._calls.active
            if not operation["cancelled"]:
                self._stop_local(end_run=True)  # cancellation precedes all waits
                operation["cancelled"] = True
            with self._lock:
                context = self._active
            if context and context["observation"] and not context["finished"]:
                # Interrupt scheduler/recovery reads only. An own sequence's
                # readback finishes; the new generation fences its next step.
                context["job"].abort()
            return function(self, *args, **kwargs)
    return call


class LaMetricSkyAdapter(Adapter):
    def __init__(self, config: AdapterConfig, *, key_file, state_directory, transport=None,
                 clock=system_clock, budget=None, is_current=lambda: True, cancel=lambda: None,
                 warn=lambda code: None, end_foreign=lambda last_end: None,
                 recovery_log=lambda entry: None, reset_pin=False):
        if type(reset_pin) is not bool:
            raise AdapterError("bad-request")
        if config.adapter != "lametric-sky" or config.mode != "direct":
            raise AdapterError("ha-unbound" if config.mode == "home-assistant" else "bad-request")
        self.config, self.clock = config, clock
        self._key = OwnerKeyFile(key_file)
        self._state = PrivateState(state_directory)
        self._pin = PrivatePin(state_directory)
        if not config.listed_only:
            if reset_pin and (not self._pin.trusted or not self._pin.data["reset_consumed"]):
                self._pin.trusted = True
                self._pin.update(pin=None, reset_consumed=True)
            elif not reset_pin and self._pin.trusted and self._pin.data["reset_consumed"]:
                self._pin.update(reset_consumed=False)
            elif self._state.trusted and self._state.legacy_pin and self._pin.trusted and self._pin.data["pin"] is None:
                self._pin.update(pin=self._state.legacy_pin)
        self._transport = transport or HTTPSTransport()
        self._budget = budget or SkyBudget(clock)
        self._is_current, self._cancel, self._warn = is_current, cancel, warn
        self._end_foreign, self._recovery_log = end_foreign, recovery_log
        self._on_foreign = None
        self._lock = threading.RLock()
        self._recovery_lock = threading.RLock()
        self._operation = _Operation()
        self._calls = threading.local()
        self.events = []  # bounded value-free dispatch ordinals for conformance/diagnostics
        self._obs = RouteObservation(selected="direct", ambiguous=not self._state.trusted
                                     or self._state.data["pending"] is not None
                                     or self._state.data["owned"] is not None)
        self._layout = self._frame = self._display = self._stream = None
        self._layout_reason = None
        self._session = None
        self._stream_observed = None
        self._observation_serial = 0
        self._generation = 0
        self._epoch = self._state.data["recovery"]["epoch"]
        if self._obs.ambiguous:
            self._epoch = max(1, self._epoch)
        self._ordinal = int(self._obs.ambiguous)
        self._pending_ordinal = self._ordinal if self._obs.ambiguous else None
        self._dispatches = {}
        self._reconciliation = None
        self._binding = (config.light, id(self))
        self._active = None
        self._recovery_after = None
        now = clock()
        # Persist only wall timestamps; a restart conservatively begins fresh
        # monotonic windows. Never reuse an earlier process's monotonic clock.
        self._last_suspicion = (now.mono if self._state.data["recovery"]["last_suspicion"]
                               is not None else None)
        pending = self._state.data["pending"]
        self._monitors = [dict(item, until=now.mono + MONITOR_SECONDS)
                          for item in self._state.data["monitor"]
                          if not (pending and pending["watch"] and
                                  item["dispatch"] == pending["dispatch"])]
        self.last_end = None
        self._run_active = False  # playback lifetime, independent of a default-look session
        self._desired = {"status": "stopped"}
        self._owned_display = None
        self._last_attempt = {}
        self.last_outcome = DispatchOutcome("not sent")
        self.last_batch = BatchOutcome()
        self._batch_components = None
        self.observation_skipped = False
        if self._obs.ambiguous:
            # A new process proves the old descriptor is closed. Monotonic
            # restart time is the new close origin, never an old wall timestamp.
            self._recovery_after = now.mono + recovery_window(self._state.data["recovery"]["k"])
            if self._state.trusted and not config.listed_only:
                pending = self._state.data["pending"] or dict(
                    target={"status": "stopped"}, dispatch=os.urandom(16).hex(), watch=False)
                try:
                    self._state.update(pending=dict(pending, aborted=True),
                                       recovery=dict(self._state.data["recovery"], epoch=self._epoch))
                except AdapterError:
                    pass  # retry durability in background, never resume

    def __repr__(self):
        return "<LaMetricSkyAdapter>"

    def set_on_foreign(self, callback):
        with self._lock:
            self._on_foreign = callback

    def observe(self):
        with self._lock:
            return self._obs

    def _check_context(self, context):
        if (not isinstance(context, DispatchContext) or not callable(context.is_current)
                or not _number(context.deadline, 0, 1e100)
                or context.is_current() is not True or self.clock().mono >= context.deadline):
            raise AdapterError("deadline-exceeded")

    def _receipt(self):
        return self._calls.active["context"]

    def _remaining(self):
        return max(0, self._receipt().deadline - self.clock().mono - RESPONSE_SECONDS)

    def _result(self, outcome="accepted", **kwargs):
        with self._lock:
            epoch = kwargs.pop("quarantine_epoch", self._epoch if self._obs.ambiguous else None)
            return DispatchResult(outcome, quarantine_epoch=epoch, **kwargs)

    def _dispatch_result(self, operation, *, error, value):
        if isinstance(value, dict) and operation["published_frame"] is not self._frame:
            error = "deadline-exceeded"
        components = tuple(_OUTCOMES[item.classification] for item in operation["components"])
        cancelled = operation["cancelled"] or operation["generation"] != self._generation
        if error == "deadline-exceeded":
            cancelled |= bool(components)
        if "uncertain" in components:
            word = self.truth().connection["blocked"]
            outcome, cancelled = "uncertain", True
            error = word if word in ("syncing", "sync-unknown") else "ambiguous-command"
        elif error:
            if (operation["complete"] and components and all(item == "accepted" for item in components)
                    and error in ("deadline-exceeded", "internal")):
                outcome = "accepted"
            else:
                if components and components[-1] == "accepted":
                    components += ("not-sent",)
                outcome = ("known-partial" if "accepted" in components or "known-partial" in components else
                           "definitely-rejected" if "definitely-rejected" in components else "not-sent")
        else:
            outcome = "accepted"
        if error and components:
            with self._lock:
                if (self._frame is operation["published_frame"] or self._frame is operation["previous_frame"]
                        and self._generation == operation["generation"]):
                    self._frame = None
        with self._lock:
            epoch = self._epoch if self._obs.ambiguous else operation["quarantine_epoch"] if outcome == "uncertain" else None
        return self._result(outcome, error=error, cancelled=bool(cancelled), components=components,
            quarantine_epoch=epoch,
            frame=deepcopy(value) if error is None and isinstance(value, dict) else None,
            pairing=value if error is None and isinstance(value, PairingReply) else None)

    @property
    def verified_direct(self):
        with self._lock:
            return self._stream is not None and self._obs.direct_paired

    def snapshot(self):
        with self._lock:
            pending = self._pending_ordinal
            quarantine = (QuarantineState(self._epoch, "direct", ("canvas", "display", "stream"),
                (pending,) if pending is not None else (), self._binding) if self._obs.ambiguous else None)
            records = dict(self._dispatches)
            if quarantine and pending not in records:
                records[pending] = DispatchRecord(pending, self._epoch, "uncertain")
            return deepcopy(AdapterSnapshot(self._obs, self._generation, quarantine,
                                             self._reconciliation, tuple(records.values())[-32:]))

    def connection_refusal(self, *, mode, fallback):
        with self._lock:
            if self.config.listed_only:
                return "listed-only"
            if mode not in ("direct", "home-assistant") or type(fallback) is not bool:
                return "bad-request"
            if mode == "home-assistant" or fallback:
                return "ha-unbound"
            return None

    def configure_connection(self, *, mode, fallback):
        with self._lock:
            error = self.connection_refusal(mode=mode, fallback=fallback)
            if error:
                return self._result("not-sent", error=error)
            self.config = replace(self.config, mode=mode, fallback=fallback)
            return self._result()

    def clear_frame(self):
        with self._lock:
            if self.config.listed_only:
                return self._result("not-sent", error="listed-only")
            self._frame = None
            return self._result()

    def cancel(self):
        if self.config.listed_only:
            return self._result("not-sent", error="listed-only")
        try:
            self._stop_local(end_run=True)
        except Exception:
            return self._result(error="internal", cancelled=True)
        return self._result(cancelled=True)

    def effect_list_valid(self, *, at):
        return False  # A8: direct native effects remain unverified

    @_mutation()
    def publish_frame(self, frame, *, context=None):
        with self._lock:
            generation, previous = self._generation, deepcopy(self._frame)
        if (previous is None or not isinstance(frame, dict) or frame.keys() != {"sent", "samples"}
                or not isinstance(frame["sent"], dict)):
            raise AdapterError("bad-request")
        program = frame["sent"].get("program")
        if not isinstance(program, str) or re.fullmatch(r"[a-z0-9-]{1,24}", program) is None:
            raise AdapterError("bad-request")
        expected = deepcopy(previous)
        expected["sent"]["program"] = program
        expected["sent"].pop("frame")
        expected["sent"]["frame"] = revision(expected)
        if frame != expected:
            raise AdapterError("bad-request")
        require_fits(dict(contract_version=3, light=self.config.light, frame=expected))
        self._check_context(self._receipt())
        with self._lock:
            if generation != self._generation or previous != self._frame:
                raise AdapterError("deadline-exceeded")
            self._check_context(self._receipt())
            self._frame = expected
            self._calls.active["published_frame"] = self._frame
            return deepcopy(expected)

    def truth(self, *, at=None):
        with self._lock:
            truth = connection_truth(self.config, self._obs, at or self.clock())
            # base v1 has no certificate-trust observation. Preserve precedence
            # and represent a mismatched pin as not-paired, not missing key.
            if getattr(self, "_pin_mismatch", False) and truth.connection["blocked"] == "needs-secret":
                return ConnectionTruth("unpaired", False, truth.reachable,
                                       dict(truth.connection, blocked="not-paired"))
            return truth

    def capabilities(self, *, at=None) -> Capabilities:
        now = at or self.clock()
        with self._lock:
            ready = self.read_layout(at=now).status == "ready"
            support = Support(self._display is not None, self._stream is not None, False, ready)
            return capabilities(self.config, self.truth(at=now), support, ready, False)

    def read_layout(self, *, at=None):
        now = at or self.clock()
        with self._lock:
            if self.config.listed_only:
                value = Layout("unavailable", reason="listed-only")
            elif not self.truth(at=now).paired:
                value = Layout("unavailable", reason="not-paired")
            elif self._layout_reason:
                value = Layout("unavailable", reason=self._layout_reason)
            elif self._layout is not None:
                value = self._layout.read(now)
            else:
                value = Layout("unavailable", reason="device-unreachable")
            return deepcopy(value)

    def read_effects(self, *, at=None):
        return Effects("unsupported", reason="not-supported")

    def read_frame(self):
        with self._lock:
            return dict(contract_version=3, light=self.config.light, frame=deepcopy(self._frame))

    def _warning(self, code):
        self._operation.notify(self._warn, warning_code(code))

    def _listed(self):
        if self.config.listed_only:
            self.last_outcome = DispatchOutcome("not sent", error="listed-only")
            raise AdapterError("listed-only")

    def _allow(self):
        self._listed()
        self.last_outcome = DispatchOutcome("not sent")
        truth = self.truth()
        if truth.state != "ready":
            self.last_outcome = DispatchOutcome("not sent", error=truth.connection["blocked"])
            raise AdapterError(truth.connection["blocked"] or "device-unreachable")
        try:
            self._key.read()
        except AdapterError:
            with self._lock:
                self._obs = replace(self._obs, direct_paired=False)
                self._pin_mismatch = False
            self._stop_local()
            raise

    def _current(self, generation):
        operation = getattr(self._calls, "active", None)
        receipt = operation["context"] if operation else None
        return (generation == self._generation and self._is_current() is True
                and (receipt is None or receipt.is_current() is True
                     and self.clock().mono < receipt.deadline))

    def capture_intent(self):
        """Engine queues this private token with work; Stop invalidates it."""
        with self._lock:
            return SkyIntent(self._generation)

    def _stop_local(self, *, end_run=False):
        with self._lock:
            self._generation += 1
            self._frame = None
            if end_run:
                self._run_active = False
        self._operation.notify(self._cancel)

    def _quarantine(self):
        with self._recovery_lock:
            with self._lock:
                self._epoch += 1
                self._obs = replace(self._obs, ambiguous=True)
                self._recovery_after = None
                epoch = self._epoch
                operation = getattr(self._calls, "active", None)
                if operation is not None:
                    operation["quarantine_epoch"] = epoch
                active = self._active
                if active and active["method"] == "PUT":
                    self._pending_ordinal = active["ordinal"]
                elif self._pending_ordinal is None:
                    self._ordinal += 1
                    self._pending_ordinal = self._ordinal
            pending = self._state.data["pending"]
            if pending is None:
                pending = dict(target={"status": "stopped"}, dispatch=os.urandom(16).hex(),
                               aborted=True, watch=False)
            if pending["aborted"]:
                self._recovery_after = self.clock().mono + recovery_window(self._state.data["recovery"]["k"])
            if self._state.trusted:
                try:
                    self._state.update(pending=pending,
                                       recovery=dict(self._state.data["recovery"], epoch=epoch))
                except AdapterError:
                    pass  # untrusted persistence remains quarantined
        self._stop_local()
        return epoch

    def _storage_recovery(self):
        """Retry a failed journal locally; never require a process restart."""
        with self._recovery_lock:
            self._quarantine()
            pending = self._state.data["pending"] or dict(
                target={"status": "stopped"}, dispatch=os.urandom(16).hex(), watch=False, aborted=True)
            active = self._active
            live = (active and active["method"] == "PUT" and not active["finished"]
                    and not active["job"].done.is_set())
            if not live:
                pending = dict(pending, aborted=True)
                self._recovery_after = self.clock().mono + recovery_window(self._state.data["recovery"]["k"])
            # Keep the repair candidate even while the disk is unavailable.
            self._state.data["pending"] = pending
            self._state.needs_repair = True

    def _reset_backoff(self):
        with self._recovery_lock:
            if (self._last_suspicion is not None and
                    self.clock().mono - self._last_suspicion >= BACKOFF_RESET_SECONDS):
                self._state.update(recovery=dict(self._state.data["recovery"],
                                                k=0, last_suspicion=None))
                self._last_suspicion = None

    def _save_monitors(self, *, expected_epoch=None, expected_dispatch=None, monitors=None):
        monitors = self._monitors if monitors is None else monitors
        return self._state.update(expected_epoch=expected_epoch, expected_dispatch=expected_dispatch,
            monitor=[{k: v for k, v in item.items() if k != "until"} for item in monitors])

    def _suspect(self, monitor):
        """Called with the recovery mutex, after recording the new baseline."""
        self._reset_backoff()
        now = self.clock()
        with self._lock:
            running = self._run_active
            self._run_active = False
            self._epoch += 1
            epoch = self._epoch
            self._ordinal += 1
            self._pending_ordinal = self._ordinal
            self._obs = replace(self._obs, ambiguous=True)
            generation = self._generation
            self._generation += 1
            self._frame = self._session = self._owned_display = None
            if running:
                self.last_end = {"reason": "foreign", "look": "none"}
                last_end = deepcopy(self.last_end)
        recovery = self._state.data["recovery"]
        k = recovery["k"] + 1
        entry = dict(code="suspected-late-write", light=self.config.light, k=k, epoch=epoch)
        pending = self._state.data["pending"]
        if pending is None:
            pending = dict(target=monitor["target"], aborted=True,
                           dispatch=os.urandom(16).hex(), watch=False)
        elif self._active and self._active["dispatch"] == pending["dispatch"]:
            # Effective work already sent must still drain/abort in the new
            # epoch. In particular, do not erase its crash-safe journal.
            self._active["epoch"] = epoch
        self._recovery_after = now.mono + recovery_window(k)
        self._last_suspicion = now.mono
        try:
            self._state.update(pending=pending,
                monitor=[{key: value for key, value in item.items() if key != "until"}
                         for item in self._monitors],
                recovery=dict(k=k, last_suspicion=now.wall, epoch=epoch,
                              journal=(recovery["journal"] + [entry])[-MAX_RECOVERY_JOURNAL:]))
        finally:
            self._operation.notify(self._cancel)
            if running:
                if self._on_foreign is not None:
                    self._operation.notify(self._on_foreign, generation)
                else:
                    self._operation.notify(self._end_foreign, last_end)
        self._warning("suspected-late-write")
        self._operation.notify(self._recovery_log, dict(entry))

    @staticmethod
    def _validate(method, path, reply):
        if reply.status in (401, 403):
            return "definitely rejected", "needs-secret"
        body = reply.body
        if reply.status == 200 and (isinstance(body, dict) and not body.get("errors")
                                   or method == "GET" and path.endswith("/display")):
            try:
                if method == "GET":
                    if path == "/api/v2/device":
                        if body.get("model") != "sa5":
                            return "definitely rejected", "unsupported"
                    elif path.endswith("/display"):
                        _display(body)
                    else:
                        _stream(body)
                elif path.endswith("/display"):
                    # SKY success envelope; a bare status does not establish application.
                    if "success" in body:
                        success = body["success"]
                        if success["path"].lstrip("/") != path.lstrip("/"):
                            raise ValueError()
                        display = success["data"]
                    else:
                        display = body
                    if (not _integer(display["brightness"], 0, 100)
                            or display["brightness_mode"] not in ("manual", "auto")):
                        raise ValueError()
                else:
                    success = body["success"]
                    data = success["data"]
                    if success["path"].lstrip("/") != path.lstrip("/"):
                        raise ValueError()
                    if path.endswith("/start"):
                        if (_stream_status(data["status"]) != "receiving" or
                                re.fullmatch(r"[0-9a-fA-F]{32}", data["session_id"]) is None
                                or not _integer(data["port"], 1, 65535)
                                or data["canvas"]["render_mode"] != "pixel"
                                or data["canvas"]["fill_type"] != "scale"):
                            raise ValueError()
                    elif _stream_status(data["status"]) != "stopped":
                        raise ValueError()
                return "accepted", None
            except AdapterError as error:
                if method == "GET":
                    return "definitely rejected", error.word
            except (ValueError, KeyError, TypeError, AttributeError):
                pass
        # Vendor error codes/application semantics beyond authentication are
        # undocumented. Neither a 400/429 nor an arbitrary error body proves no write.
        return ("uncertain" if method == "PUT" else "definitely rejected"), "device-unreachable"

    @_control_errors
    def _request(self, method, path, body=None, *, target=None, deadline=None,
                 generation=None, recovery=False, owned_stop=False, observation=False):
        operation = getattr(self._calls, "active", None)
        receipt = operation["context"] if operation else None
        if receipt is not None:
            self._check_context(receipt)
            deadline = receipt.deadline if deadline is None else min(deadline, receipt.deadline)
        elif deadline is None:
            raise AdapterError("deadline-exceeded")
        generation = self._generation if generation is None else generation
        def recovery_current():
            return ((self._epoch if recovery else self._generation) == generation and (method == "GET" or
                    self._state.data["owned"] is not None and self._state.trusted
                    and not self._state.needs_repair and self._obs.direct_paired
                    and self._obs.guard_known and not self._obs.external_sync
                    and fresh(self._obs.direct_health, self.clock().mono, 30)))
        # An owner-change stop is controller cleanup after playback has ended;
        # it uses durable ownership and safety guards, not the ended run token.
        route_current = recovery_current if recovery or owned_stop else (
            lambda: generation == self._generation and self._is_current() is True)
        current = lambda: (route_current() and (receipt is None or receipt.is_current() is True
                          and self.clock().mono < receipt.deadline)
                          and (method != "GET" or self._operation.read_permitted()))
        self._listed()  # listed-only never even authenticates a device
        try:
            secret = self._key.read()
        except AdapterError:
            with self._lock:
                self._obs = replace(self._obs, direct_paired=False)
                self._pin_mismatch = False
            self._stop_local()
            raise
        if not self._budget.acquire(deadline, current, observation=method == "GET"):
            self.last_outcome = DispatchOutcome("not sent", cancelled=not current(), error="deadline-exceeded")
            raise AdapterError("deadline-exceeded")
        job = Exchange()
        with self._lock:
            if method == "PUT":
                self._ordinal += 1
            ordinal = self._ordinal
        context = {"job": job, "method": method, "path": path, "target": target,
                   "observation": method == "GET" and (observation or recovery),
                   "generation": generation, "current": current, "late": False,
                   "finished": False, "timer": None, "deadline": deadline,
                   "decided": threading.Event(), "epoch": self._epoch,
                   "dispatch": os.urandom(16).hex(), "batch": self._batch_components,
                   "ordinal": ordinal, "operation": operation}
        job.permitted = lambda: current() and self.clock().mono + RESPONSE_SECONDS <= deadline
        job.connect_timeout = lambda: max(.001, deadline - self.clock().mono - RESPONSE_SECONDS)
        try:
            if not current():
                raise AdapterError("deadline-exceeded")
            if not self._pin.trusted:
                raise AdapterError("not-paired")
            if self._pin.needs_repair:
                self._pin.update()
            pin = self._pin.data["pin"]
            if pin is None and path != "/api/v2/device":
                raise AdapterError("not-paired")
            if method == "PUT":
                changes = dict(pending={"target": target, "aborted": False,
                                        "dispatch": context["dispatch"], "watch": True})
                if path.endswith("/start"):
                    changes["owned"] = dict(dispatch=context["dispatch"], session_id=None, port=None)
                self._state.update(**changes)
            with self._lock:
                if method == "GET" and not current():
                    raise AdapterError("deadline-exceeded")
                self._active = context
        except AdapterError as error:
            self.last_outcome = DispatchOutcome("not sent", error=error.word)
            if error.word == "not-paired":
                with self._lock:
                    self._obs = replace(self._obs, direct_paired=False)
                    self._pin_mismatch = True
            self._budget.release()
            raise

        def finish():
            job.worker_id = threading.get_ident()
            try:
                job.reply = self._transport.run(job, method, path, body, secret, pin,
                                                max(.001, deadline - self.clock().mono) + DRAIN_SECONDS)
            except AdapterError as error:
                job.error = error.word
            except Exception:
                # Never retain/rethrow a raw upstream exception, payload or credential.
                job.error = "device-unreachable"
            finally:
                job.close(completed=job.reply is not None)
                job.received.set()
                # The caller settles the deadline before the drainer is allowed
                # to retire a journal. This prevents a just-completed reply from
                # erasing recovery state while the caller enters quarantine.
                context["decided"].wait()
                if context["late"]:
                    try:
                        self._finish(context)
                    finally:
                        self._budget.release()
                        job.done.set()

        threading.Thread(target=finish, daemon=True, name="sky-request").start()
        if not job.received.wait(max(0, deadline - self.clock().mono)):
            with self._lock:
                if not context["finished"]:
                    context["late"] = True
                    if method == "PUT" and job.transmitted:
                        self.last_outcome = DispatchOutcome("uncertain", cancelled=True,
                                                            error="ambiguous-command")
                        if context["batch"] is not None:
                            context["batch"].append(self.last_outcome)
                        if operation is not None:
                            operation["components"].append(self.last_outcome)
            if method == "PUT" and job.transmitted:
                context["epoch"] = self._quarantine()
                with self._lock:
                    self._dispatches[ordinal] = DispatchRecord(ordinal, context["epoch"], "uncertain", draining=True)
            else:
                self._stop_local() if method == "PUT" else None
            if method == "GET":
                # Reads cannot mutate the device: close promptly rather than
                # holding the controller permit through a write drain window.
                context["decided"].set()
                job.abort()
                raise AdapterError("deadline-exceeded")
            timer = threading.Timer(DRAIN_SECONDS, lambda: self._abort_context(context))
            timer.daemon = True
            context["timer"] = timer
            context["decided"].set()
            timer.start()
            raise AdapterError("ambiguous-command" if method == "PUT" and job.transmitted
                               else "deadline-exceeded")
        context["decided"].set()
        try:
            self._finish(context)
        finally:
            self._budget.release()
            job.done.set()
        if job.error:
            raise AdapterError("ambiguous-command" if method == "PUT" and
                               context["outcome"].classification == "uncertain"
                               else job.error) from None
        classification, error = self._validate(method, path, job.reply)
        if error:
            if method == "PUT" and classification == "uncertain":
                error = "ambiguous-command"
            raise AdapterError(error)
        return job.reply

    def _finish(self, context):
        job, method = context["job"], context["method"]
        if job.reply is not None:
            classification, error = self._validate(method, context["path"], job.reply)
        else:
            classification = "uncertain" if method == "PUT" and job.transmitted else "not sent"
            error = job.error or "device-unreachable"
        cancelled = context["late"] or not context["current"]()
        uncertain = method == "PUT" and classification == "uncertain"
        outcome = DispatchOutcome(classification, cancelled, error, context["late"], job.evidence)
        with self._lock:
            context["finished"] = True
            self.last_outcome = context["outcome"] = outcome
            if error == "needs-secret":
                self._obs = replace(self._obs, direct_paired=False)
                self._pin_mismatch = False
            elif error == "not-paired":
                self._obs = replace(self._obs, direct_paired=False)
                self._pin_mismatch = True
        if uncertain and not self.observe().ambiguous:
            context["epoch"] = self._quarantine()
        if error in ("needs-secret", "not-paired"):
            self._stop_local()
        if method == "PUT":
            try:
                if classification == "accepted":
                    if context["path"].endswith("/start"):
                        owned = self._state.data["owned"]
                        if owned and owned["dispatch"] == context["dispatch"]:
                            data = job.reply.body["success"]["data"]
                            self._state.update(owned=dict(owned, session_id=data["session_id"], port=data["port"]))
                    elif context["path"].endswith("/stop"):
                        self._state.update(owned=None)
                if self.observe().ambiguous:
                    closed = (job.evidence.verified or job.reply is not None
                              and job.evidence.descriptor_closed and job.evidence.wrappers_closed)
                    if closed and context["epoch"] == self._epoch:
                        changed = self._state.update(expected_dispatch=context["dispatch"],
                            expected_epoch=context["epoch"],
                            pending={"target": context["target"], "aborted": True,
                                     "dispatch": context["dispatch"], "watch": True})
                        if changed:
                            self._recovery_after = max(self._recovery_after or 0,
                                                       self.clock().mono + SKY_SETTLE_SECONDS)
                else:
                    self._state.update(expected_dispatch=context["dispatch"], pending=None)
            except AdapterError:
                self._storage_recovery()
                job.error = "persistence-failed"
            if context["batch"] is not None:
                context["batch"].append(outcome)
            if context["operation"] is not None and not context["late"]:
                context["operation"]["components"].append(outcome)
            with self._lock:
                self._dispatches[context["ordinal"]] = DispatchRecord(context["ordinal"], context["epoch"],
                    _OUTCOMES[classification], late_reply=context["late"])
                self.events.append(context["ordinal"])
                del self.events[:-32]
                while len(self._dispatches) > 32:
                    self._dispatches.pop(next(iter(self._dispatches)))
        self._budget.result(classification == "accepted",
                            job.reply.retry_after if job.reply else None)
        if job.reply and isinstance(job.reply.body, dict) and job.reply.body.get("warnings"):
            self._warning("unknown-warning")
        if context["timer"] is not None:
            context["timer"].cancel()

    def _abort_context(self, context):
        job = context["job"]
        evidence = job.abort()
        if (context["method"] == "PUT" and self.observe().ambiguous
                and context["epoch"] == self._epoch):
            if evidence.verified:
                try:
                    changed = self._state.update(expected_dispatch=context["dispatch"],
                        expected_epoch=context["epoch"],
                        pending={"target": context["target"], "aborted": True,
                                 "dispatch": context["dispatch"], "watch": True})
                    if changed:
                        self._recovery_after = max(self._recovery_after or 0,
                                                   self.clock().mono + SKY_SETTLE_SECONDS)
                except AdapterError:
                    pass
            else:
                self._warning("abort-unverified")
        return evidence

    def invalidate(self, surface):
        """Explicit device/config invalidation permits an early scheduler read."""
        if surface not in ("health", "layout", "effect-list", "current"):
            return self._result("not-sent", error="bad-request")
        if self.config.listed_only:
            return self._result("not-sent", error="listed-only")
        self._last_attempt.pop(surface, None)
        return self._result()

    @_mutation(passive=True)
    def refresh(self, surface, *, context=None):
        if surface not in ("health", "layout", "effect-list", "current"):
            raise AdapterError("bad-request")
        if self.config.listed_only or surface == "effect-list":
            return
        # Own off/restore/start is one operation across its HTTP requests. A
        # scheduler read may not classify an intermediate display as foreign.
        # Skip without consuming its poll slot; it remains due after the writer.
        if not self._operation.acquire(blocking=False):
            self.observation_skipped = True
            self._warning("observation-skipped")
            raise AdapterError("deadline-exceeded")
        try:
            return self._refresh(surface)
        finally:
            self._operation.release()

    def _refresh(self, surface, *, pairing=False):
        generation = self._generation
        started = self.clock()
        self.observation_skipped = False
        if not pairing and surface in self._last_attempt and started.mono - self._last_attempt[surface] < 5:
            self.observation_skipped = True
            raise AdapterError("deadline-exceeded")
        self._last_attempt[surface] = started.mono
        try:
            if surface == "health":
                reply = self._request("GET", "/api/v2/device", generation=generation, observation=True)
                # Commit TOFU only for an authenticated, validated SKY device.
                if not self._current(generation):
                    raise AdapterError("deadline-exceeded")
                if self._pin.data["pin"] is None:
                    if not reply.fingerprint or not re.fullmatch(r"[0-9a-f]{64}", reply.fingerprint):
                        raise AdapterError("not-paired")
                    self._pin.update(pin=reply.fingerprint)
                with self._lock:
                    if self._current(generation):
                        self._pin_mismatch = False
                        self._obs = replace(self._obs, direct_paired=True, direct_health=self.clock().mono,
                                            checked_at=started.wall, supported=True)
            else:
                if not self.observe().direct_paired:
                    raise AdapterError("needs-secret")
                stream = _stream(self._request("GET", "/api/v2/device/stream", generation=generation,
                                               observation=True).body)
                try:
                    display = _display(self._request("GET", "/api/v2/device/display", generation=generation,
                                                     observation=True).body)
                except AdapterError as error:
                    if error.word != "unsupported":
                        raise
                    display = None
                cache, layout_reason = None, None
                if surface == "layout":
                    try:
                        cache = _layout(stream, self.clock(), self.config.light)
                    except AdapterError as error:
                        if error.word not in ("layout-size-limit", "size-limit"):
                            raise
                        layout_reason = "size-limit"
                with self._lock:
                    if not self._current(generation):
                        raise AdapterError("deadline-exceeded")
                    changed = self._stream is not None and any(
                        self._stream[k] != stream[k] for k in ("width", "height"))
                    self._stream, self._display = stream, display
                    self._stream_observed = self.clock().mono
                    self._observation_serial += 1
                    if surface == "layout":
                        self._layout, self._layout_reason = cache, layout_reason
                    elif changed:
                        self._layout, self._layout_reason = None, "invalid-layout"
                if changed:
                    self._stop_local()
                    self.invalidate("layout")
                self._check_ownership(stream, display)
        except AdapterError as error:
            if error.word == "persistence-failed":
                self._storage_recovery()
            if (error.word == "deadline-exceeded" or not self._current(generation)
                    and error.word not in ("needs-secret", "not-paired")):
                self._last_attempt.pop(surface, None)
                self.observation_skipped = True
                self._warning("observation-skipped")
                raise AdapterError("deadline-exceeded") from None
            with self._lock:
                if not self._current(generation) and error.word not in ("needs-secret", "not-paired"):
                    return
                if surface == "health":
                    self._obs = replace(self._obs, checked_at=started.wall,
                                        supported=False if error.word == "unsupported" else self._obs.supported,
                                        direct_health=None)
                elif error.word in ("unsupported", "layout-size-limit", "size-limit"):
                    self._stream, self._stream_observed = None, None
                    self._layout, self._layout_reason = None, ("size-limit" if error.word != "unsupported"
                                                              else "invalid-layout")
                elif self._layout is not None:
                    self._layout = replace(self._layout, failed=True)
            if surface == "health" and error.word in ("unsupported", "device-unreachable"):
                self._stop_local()
            raise

    def _check_ownership(self, stream, display, *, recovery=False):
        state = dict(status=stream["status"], **(display or {}))
        with self._recovery_lock:
            changed, suspicions = False, []
            for monitor in self._monitors:
                if monitor["consumed"] or self.clock().mono > monitor["until"]:
                    continue
                target = monitor["target"]
                if not all(key in state for key in target):
                    continue  # incomplete evidence cannot become a baseline
                matches = all(state[key] == value for key, value in target.items())
                transition = matches and not monitor["baseline"]
                changed |= monitor["baseline"] != matches
                monitor["baseline"] = matches
                if transition and any(self._desired.get(key) != value for key, value in target.items()):
                    monitor["consumed"] = True
                    suspicions.append(monitor)
            if suspicions:
                # All matching commands are consumed by this one transition;
                # identical historical writes cannot multiply the incident.
                self._suspect(suspicions[0])
                return
            if changed:
                self._save_monitors()
        owned = self._state.data["owned"] is not None
        foreign = stream["status"] == "receiving" and not owned
        lost = stream["status"] == "stopped" and self._session is not None
        diverged = (self._session is not None and display is not None and self._owned_display is not None
                    and not _display_matches(display, self._owned_display))
        saved = self._state.data["saved"]
        changed_off = (saved is not None and display is not None
                       and (display["brightness"] != display["minimum"] or display["brightness_mode"] != "manual"))
        if changed_off:
            self._state.update(saved=None)
        if stream["status"] == "stopped" and owned:
            active = self._active
            pending = self._state.data["pending"]
            settled = (pending is None or recovery and pending["aborted"]
                       and self._recovery_after is not None and self.clock().mono >= self._recovery_after)
            if settled and not (active and active["method"] == "PUT" and not active["finished"]):
                self._state.update(owned=None)
        with self._lock:
            new_foreign = foreign and not self._obs.external_sync
            self._obs = replace(self._obs, external_sync=foreign)
            if lost:
                self._session = None
        if new_foreign or lost or diverged or changed_off:
            generation = self._generation
            self._stop_local()
            with self._lock:
                running = self._run_active
                self._run_active = False
                if running:
                    self.last_end = {"reason": "foreign", "look": "none"}
                    last_end = deepcopy(self.last_end)
            if running:
                if self._on_foreign is not None:
                    self._operation.notify(self._on_foreign, generation)
                else:
                    self._operation.notify(self._end_foreign, last_end)
            if diverged:
                # This is an observed owner change, not an uncertain command
                # or a disk failure. Retain ownership until an ordinary guarded
                # stop is accepted; only a genuinely uncertain stop quarantines.
                self._allow()
                self._stop_stream(self._generation, owner_change=True)
                self._owned_display = None
            self._warning("ownership-lost")

    def maintenance(self, *, context=None):
        """Compatibility scheduler hook; clearance is consumed via snapshot()."""
        return self.reconcile(epoch=self._epoch, context=context)

    @_mutation()
    def reconcile(self, *, epoch, context=None):
        """Only a matching epoch can enter the existing A7 recovery procedure."""
        if type(epoch) is not int or epoch < 1:
            raise AdapterError("bad-request")
        with self._lock:
            if not self._obs.ambiguous:
                return
            if epoch != self._epoch:
                raise AdapterError("ambiguous-command")
        if not self._operation.acquire(blocking=False):
            raise AdapterError("deadline-exceeded")
        try:
            cleared = self._maintenance()
            if not cleared and self.observe().ambiguous:
                components = self._calls.active["components"]
                if components and all(item.classification == "accepted" for item in components):
                    self._calls.active["complete"] = True  # accepted owned recovery stop; still quarantined
                else:
                    raise AdapterError("ambiguous-command")
        finally:
            self._operation.release()

    def _maintenance(self):
        try:
            self._reset_backoff()
        except AdapterError:
            self._quarantine()
            return False
        context = self._active
        if context and context["late"] and not context["job"].done.is_set():
            if self.clock().mono >= context["deadline"] + DRAIN_SECONDS:
                self._abort_context(context)
        with self._lock:
            epoch = self._epoch
            observation_serial = self._observation_serial
            eligible = (self._obs.ambiguous and self._recovery_after is not None
                        and self.clock().mono >= self._recovery_after
                        and self._obs.direct_paired
                        and (not self._state.trusted or self._state.data["pending"] is not None
                             and self._state.data["pending"]["aborted"]))
        if not eligible:
            return False
        try:
            stream = _stream(self._request("GET", "/api/v2/device/stream", recovery=True, generation=epoch).body)
            display = _display(self._request("GET", "/api/v2/device/display", recovery=True, generation=epoch).body)
            if epoch != self._epoch:
                return False
            if not self._state.trusted:
                # The pin has been validated independently. Unknown ownership
                # remains foreign; repair never invents permission to stop it.
                self._state.data["pending"] = dict(target={"status": "stopped"}, aborted=True,
                                                   dispatch=os.urandom(16).hex(), watch=False)
                self._state.data["recovery"]["epoch"] = epoch
                self._state.rebuild()
            elif self._state.needs_repair:
                self._state.update()
            self._check_ownership(stream, display, recovery=True)
            pending = self._state.data["pending"]
            if epoch != self._epoch or pending is None:
                return False
            stop_owned = False
            with self._recovery_lock:
                # Persist the watch while the dispatch is STILL unretired.
                # A suspicion recovery never creates a second watch for the
                # original command, which has already consumed its incident.
                if epoch != self._epoch:
                    return False
                monitors = list(self._monitors)
                if pending["watch"] and not any(item["dispatch"] == pending["dispatch"]
                                                for item in monitors):
                    # Never evict an unexpired, unconsumed diagnostic watch.
                    # Repeated restarts can conservatively extend watches;
                    # if all slots are occupied, clearance waits for expiry.
                    if len(monitors) >= MAX_MONITORS:
                        monitors = [item for item in monitors
                            if not item["consumed"] and self.clock().mono <= item["until"]]
                        if len(monitors) >= MAX_MONITORS:
                            return False
                    state = dict(status=stream["status"], **display)
                    monitors.append(dict(target=pending["target"],
                        dispatch=pending["dispatch"], consumed=False,
                        baseline=all(state.get(key) == value for key, value in pending["target"].items()),
                        until=self.clock().mono + MONITOR_SECONDS))
                if not self._save_monitors(expected_epoch=epoch, expected_dispatch=pending["dispatch"],
                                           monitors=monitors):
                    return False
                if stream["status"] == "receiving" and self._state.data["owned"] is not None:
                    # The reviewed owned-stream recovery stop is the ONLY
                    # quarantine write. Auth/pin, fresh health and complete
                    # observation, epoch, budget and journal guards all apply.
                    if (epoch != self._epoch or observation_serial != self._observation_serial
                            or not fresh(self._obs.direct_health, self.clock().mono, 30)
                            or not self._obs.guard_known or self._obs.external_sync):
                        return False
                    self._monitors = monitors
                    with self._lock:
                        self._desired["status"] = "stopped"
                        self._session = self._owned_display = None
                    stop_owned = True
                else:
                    # Durable retirement precedes publishing clearance. A disk
                    # failure must leave the output visibly quarantined.
                    if (epoch != self._epoch or observation_serial != self._observation_serial
                            or not self._obs.direct_paired):
                        return False
                    self._check_context(self._receipt())
                    if not self._state.update(expected_epoch=epoch,
                            expected_dispatch=pending["dispatch"], pending=None):
                        return False
                    with self._lock:
                        stable = epoch == self._epoch and observation_serial == self._observation_serial
                        try:
                            self._check_context(self._receipt())
                        except Exception:
                            stable = False
                        if stable:
                            self._obs = replace(self._obs, ambiguous=False,
                                                external_sync=stream["status"] == "receiving")
                            self._monitors = monitors
                            self._stream, self._display = stream, display
                            self._session = self._owned_display = self._frame = None
                            self._stream_observed = self.clock().mono
                            self._recovery_after = None
                            self._observation_serial += 1
                            self._run_active = False
                            self._reconciliation = ReconciliationSnapshot(epoch, self.clock(),
                                self._ordinal, dict(stream=deepcopy(stream), display=deepcopy(display)),
                                ordered=False, control_complete=True, ownership_complete=True,
                                device_derived=True, cleared_by_relaxation=True)
                            self._dispatches = {ordinal: replace(record, cleared_by_relaxation=True)
                                if record.epoch == epoch else record for ordinal, record in self._dispatches.items()}
                    if not stable:
                        if epoch == self._epoch:
                            self._quarantine()
                        return False
            if stop_owned:
                # Never hold the recovery or cache mutex over network I/O.
                self._request("PUT", "/api/v2/device/stream/stop", {}, target={"status": "stopped"},
                              recovery=True, generation=epoch)
                return False  # S and another complete observation follow
            self._warning("cleared-by-relaxation")
            return True
        except AdapterError:
            if self._state.needs_repair:
                self._storage_recovery()
            raise

    def _start_stream(self, generation, deadline, *, brightness_percent=None):
        self._allow()
        if not fresh(self._stream_observed, self.clock().mono, 30) or self._stream is None:
            raise AdapterError("cache-stale")
        if self._session is not None:
            if brightness_percent is not None:
                self._write_display(brightness_percent, generation, deadline)
            return
        if self._stream["status"] != "stopped":
            raise AdapterError("syncing")
        saved = self._state.data["saved"]
        if saved is not None or brightness_percent is not None:
            # Do neither write if even the nominal, start-spaced preparation
            # cannot leave room for stream/start and the response margin.
            if not self._budget.fits(3, deadline):
                raise AdapterError("deadline-exceeded")
            # A12 default look replaces the saved off baseline with its intended
            # percentage in the same preparation, never a second restore/write.
            self._write_display(saved["brightness"] if brightness_percent is None else brightness_percent,
                generation, deadline, mode=saved["brightness_mode"] if brightness_percent is None else "manual")
        reply = self._request("PUT", "/api/v2/device/stream/start", deepcopy(START_BODY),
                              target={"status": "receiving"}, generation=generation, deadline=deadline)
        if saved is not None:
            self._state.update(saved=None)
        data = reply.body["success"]["data"]
        with self._lock:
            if self._current(generation):
                self._session = (data["session_id"], data["port"])
                self._desired["status"] = "receiving"
                self._owned_display = deepcopy(self._display)
                self._stream = dict(self._stream, status="receiving")

    def _stop_stream(self, generation, *, owner_change=False):
        if self._session is None:
            return
        if self._stream is None or not fresh(self._stream_observed, self.clock().mono, 30):
            raise AdapterError("cache-stale")
        self._request("PUT", "/api/v2/device/stream/stop", {},
                      target={"status": "stopped"}, generation=generation, owned_stop=owner_change)
        with self._lock:
            if generation == self._generation and (owner_change or self._is_current()):
                self._session = None
                self._desired["status"] = "stopped"
                self._stream = dict(self._stream, status="stopped")

    @_mutation()
    @_control_errors
    def start_stream(self, *, intent: SkyIntent | None = None, context=None):
        """Scheduler Start preparation: restore brightness, then start, no pixels.

        Preparation retains the scheduler's one bounded receipt across restore
        and start. The engine subsequently supplies its evaluated colour frame.
        """
        generation = self._generation if intent is None else intent.generation
        self._allow()
        if not self._current(generation):
            raise AdapterError("deadline-exceeded")
        if not self._operation.acquire(timeout=self._remaining()):
            raise AdapterError("deadline-exceeded")
        try:
            self._start_stream(generation, self._receipt().deadline)
            self._calls.active["complete"] = True
            with self._lock:
                if not self._current(generation):
                    raise AdapterError("deadline-exceeded")
                self._run_active = True
        finally:
            self._operation.release()

    @_mutation(stopping=True)
    @_control_errors
    @_stop_control
    def stop_stream(self, *, context=None):
        """Scheduler playback-end hook, without a display/default look."""
        self._allow()
        generation = self._generation
        if not self._operation.acquire(timeout=self._remaining(), priority=True):
            raise AdapterError("deadline-exceeded")
        try:
            self._stop_stream(generation)
            self._calls.active["complete"] = True
        finally:
            self._operation.release()

    def _write_display(self, brightness, generation, deadline, *, mode="manual", complete=False):
        if self._display is None:
            raise AdapterError("unsupported")
        brightness = max(self._display["minimum"], min(self._display["maximum"], brightness))
        target = {"brightness": brightness, "brightness_mode": mode}
        self._request("PUT", "/api/v2/device/display", target, target=target,
                      generation=generation, deadline=deadline)
        if complete:
            self._calls.active["complete"] = True
        try:
            display = _display(self._request("GET", "/api/v2/device/display", generation=generation,
                                             deadline=deadline).body)
        except AdapterError as error:
            # Only a malformed application observation disproves support.
            # Cancellation, abort and transport failure leave the cache intact.
            if error.word == "unsupported":
                with self._lock:
                    if not self._current(generation):
                        raise AdapterError("deadline-exceeded") from None
                    if self._active["outcome"].classification == "definitely rejected":
                        self._display = None
            raise
        with self._lock:
            if not self._current(generation):
                raise AdapterError("deadline-exceeded")
            if not _display_matches(display, target):
                self._display = None
                raise AdapterError("unsupported")
            self._display = display
            self._desired.update(target)
            if self._session is not None:
                self._owned_display = deepcopy(display)

    @_mutation()
    @_control_errors
    def apply_colours(self, frame: ColourFrame, *, intent: SkyIntent | None = None, context=None):
        generation = self._generation if intent is None else intent.generation
        self._allow()
        if not self._current(generation):
            raise AdapterError("deadline-exceeded")
        _settings(frame.settings)
        if (not _number(frame.phase, 0, 1) or frame.phase == 1 or not frame.samples
                or len(frame.samples) > MAX_FRAME_SAMPLES or
                any(not isinstance(s, Sample) or not _colour(s.colour) for s in frame.samples)):
            raise AdapterError("bad-request")
        layout = self.read_layout()
        if layout.reason == "size-limit":
            raise AdapterError("layout-size-limit")
        if layout.reason == "invalid-layout":
            raise AdapterError("unsupported")
        if layout.status != "ready" or frame.layout_revision != layout.revision:
            raise AdapterError("cache-stale")
        if [s.point for s in frame.samples] != [p["id"] for p in layout.path["points"]]:
            raise AdapterError("bad-request")
        sent = public_times(dict(at=self.clock().wall, route="direct", **asdict(frame.settings),
                                effect=None, confirmation="handoff"))
        public = [asdict(s) for s in frame.samples]
        result = dict(sent=dict(sent, frame=revision(dict(sent=sent, samples=public))), samples=public)
        require_fits(dict(contract_version=3, light=self.config.light, frame=result))
        by_point = {sample.point: sample.colour for sample in frame.samples}
        width, height = layout.geometry["pixel"]["width"], layout.geometry["pixel"]["height"]
        if self._stream is None or (width, height) != (self._stream["width"], self._stream["height"]):
            raise AdapterError("cache-stale")
        data = b"".join(rgb888(by_point[f"pixel:{x}:{y}"], frame.settings.brightness)
                        for y in range(height) for x in range(width))
        deadline = self._receipt().deadline
        if not self._operation.acquire(timeout=max(0, deadline-self.clock().mono-RESPONSE_SECONDS)):
            raise AdapterError("deadline-exceeded")
        components = self._batch_components = []
        try:
            self._start_stream(generation, deadline)
            self._allow()
            if not self._current(generation) or self.read_layout().revision != frame.layout_revision:
                raise AdapterError("deadline-exceeded")
            with self._lock:
                if not self._current(generation):
                    raise AdapterError("deadline-exceeded")
                self._run_active = True
            if not self._budget.datagram():
                self.last_outcome = DispatchOutcome("not sent", error="deadline-exceeded")
                raise AdapterError("deadline-exceeded")
            if self._session is None:
                raise AdapterError("device-unreachable")
            session, port = self._session
            packet = lmsp_packet(session, width, height, data)
            if not self._current(generation):
                raise AdapterError("deadline-exceeded")
            try:
                handed_off = self._transport.send(port, packet)
            except Exception:
                handed_off = False
            if not handed_off:
                self.last_outcome = DispatchOutcome("not sent", error="device-unreachable")
                raise AdapterError("device-unreachable")
            self._calls.active["components"].append(DispatchOutcome("accepted"))
            self._calls.active["complete"] = True
            with self._lock:
                if not self._current(generation):
                    raise AdapterError("deadline-exceeded")
                self._frame = deepcopy(result)
                self._calls.active["published_frame"] = self._frame
                self.last_outcome = DispatchOutcome("accepted")
                components.append(self.last_outcome)
            return deepcopy(result)
        except AdapterError as error:
            if not components or components[-1].error is None:
                components.append(DispatchOutcome("not sent", error=error.word))
            raise
        finally:
            self.last_batch = _batch_outcome(components)
            self._batch_components = None
            self._operation.release()

    @_mutation()
    @_control_errors
    def play_effect(self, effect, settings, *, context=None):
        self._allow()
        raise AdapterError("unsupported")

    @_mutation()
    @_control_errors
    @_stop_control
    def set_power(self, on, *, colour=None, brightness=200, transition=2, stop=False, brightness_percent=None, context=None):
        """Approximate off/default under one receipt; SKY has no documented fade."""
        self._allow()
        if (type(on) is not bool or type(stop) is not bool or not _integer(brightness, 1, 254)
                or not _number(transition, 0, 3600)
                or colour is not None and not _colour(dict(colour))):
            raise AdapterError("bad-request")
        if self._display is None:
            raise AdapterError("unsupported")
        if brightness_percent is not None and not _integer(brightness_percent, 1, 100):
            raise AdapterError("bad-request")
        generation = self._generation
        if not self._operation.acquire(timeout=self._remaining(), priority=True):
            raise AdapterError("deadline-exceeded")
        components = self._batch_components = []
        try:
            with self._lock:
                display = deepcopy(self._display)
            if display is None:
                raise AdapterError("unsupported")
            if not on:
                if self._stream is None or not fresh(self._stream_observed, self.clock().mono, 30):
                    raise AdapterError("cache-stale")
                if self._session is not None:
                    self._stop_stream(generation)
                if self._state.data["saved"] is None:
                    # The API's brightness value is stored in auto mode too;
                    # changing it only takes effect when manual mode is set.
                    self._state.update(saved={k: display[k] for k in ("brightness", "brightness_mode")})
                self._write_display(display["minimum"], generation, self._receipt().deadline, complete=True)
            else:
                # Default look is uniform, independent of the public spatial cache.
                self._start_stream(generation, self._receipt().deadline, brightness_percent=brightness_percent)
                stream = self._stream
                data = rgb888(dict(colour) if colour else {"ct": 370},
                              brightness / 254 * 100 if brightness_percent is None else 100) * (stream["width"] * stream["height"])
                if not self._current(generation) or not self._budget.datagram():
                    raise AdapterError("deadline-exceeded")
                session, port = self._session
                packet = lmsp_packet(session, stream["width"], stream["height"], data)
                if not self._current(generation):
                    raise AdapterError("deadline-exceeded")
                if not self._transport.send(port, packet):
                    raise AdapterError("device-unreachable")
                components.append(DispatchOutcome("accepted"))
                self._calls.active["components"].append(DispatchOutcome("accepted"))
                self._calls.active["complete"] = True
        except AdapterError as error:
            if not components or components[-1].error is None:
                components.append(DispatchOutcome("not sent", error=error.word))
            raise
        finally:
            self.last_batch = _batch_outcome(components)
            self._batch_components = None
            self._operation.release()

    @_mutation()
    def pairing_start(self, *, context=None):
        self._listed()
        if self.pairing_status():
            return PairingReply(200, True)
        # A privately provisioned file may appear after startup. Validate it
        # through the ordinary passive health path, within this receipt budget.
        if not self._operation.acquire(blocking=False):
            raise AdapterError("deadline-exceeded")
        try:
            self._refresh("health", pairing=True)
            return PairingReply(200, True)
        finally:
            self._operation.release()

    def pairing_status(self):
        return self.observe().direct_paired

    def close(self):
        """Fence unsent work and abort retained sockets before releasing runtime custody."""
        result = self.cancel()
        with self._lock:
            active = self._active
        if active and not active["job"].done.is_set():
            try:
                self._abort_context(active)
            except Exception:
                return self._result("not-sent", error="internal", cancelled=True)
            if not active["job"].done.wait(2):
                return self._result("not-sent", error="internal", cancelled=True)
        descriptor = getattr(self, "_runtime_lock", None)
        if descriptor is not None:
            os.close(descriptor)
            self._runtime_lock = None
        return result


class _RuntimeBinding(PrivateState):
    """Reuse private atomic custody; never adopt an unbound recovery directory."""
    filename = "sky-binding.json"

    def __init__(self, directory, binding, *, legacy_binding=None):
        self._directory = os.fspath(directory)
        self._lock = threading.RLock()
        self.trusted, self.needs_repair = True, False
        self.data = {"binding": binding}
        descriptor = self._dirfd()
        try:
            raw = _private_read(self.filename, 256, missing=True, dir_fd=descriptor, content=True)
            if raw is not None:
                try:
                    check_private_json_depth(raw)
                    saved = _decode_json(raw)
                except (ValueError, TypeError, RecursionError):
                    raise PrivateStateError() from None
                if saved == self.data:
                    pass
                elif legacy_binding is not None and saved == {"binding": legacy_binding}:
                    self.update()  # Exact current-config legacy binding only; never touch recovery/pin.
                else:
                    raise PrivateStateError()
            else:
                for name in (PrivateState.filename, PrivatePin.filename):
                    try:
                        os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    raise PrivateStateError()
                self.update()
        finally:
            os.close(descriptor)


def build_runtime_adapter(row):
    """Private optional-module seam: runtime ConstructionContext or legacy row.

    ConstructionContext reserves the runtime's binding-checked 0700 per-output
    directory and supplies its clock/foreign callback. A legacy private row
    supplies options.state_directory and row.end_foreign explicitly; optional
    reset_pin preserves its owner-operated one-shot re-pair latch. The credential
    object supplies only .path; OwnerKeyFile loads material at guarded I/O time.
    Sky binds one MAC/canvas, with no Hue bridge/entertainment-area semantics.
    Construction does no network I/O; no inline authority or implicit state path.
    """
    descriptor = None
    construction = None
    try:
        construction = row if hasattr(row, "row") else None
        if construction is not None:
            row = construction.row
        config = row.public.adapter
        if config.listed_only:
            raise AdapterError("listed-only")
        if config.adapter != "lametric-sky" or config.mode != "direct":
            raise AdapterError("ha-unbound")
        row.public.validate()
        options = dict(state_directory=str(construction.directory())) if construction else row.options
        runtime_clock = construction.clock if construction else system_clock
        if (not isinstance(options, dict) or not {"state_directory"} <= options.keys()
                or not options.keys() <= {"state_directory", "reset_pin"}
                or type(options.get("reset_pin", False)) is not bool):
            raise AdapterError("bad-request")
        end_foreign = ((lambda last_end: construction.on_foreign()) if construction
                       else getattr(row, "end_foreign", None))
        if not callable(end_foreign):
            raise AdapterError("bad-request")
        directory = os.fspath(options["state_directory"])
        credential = os.fspath(row.credential.path)
        if not os.path.isabs(directory) or not os.path.isabs(credential):
            raise AdapterError("bad-request")
        transport = HTTPSTransport(row.endpoint.address, port=row.endpoint.port)
        binding = revision(dict(identity=dict(adapter=config.physical_identity(), kind=row.public.kind,
                                devices=[d.public() for d in row.public.devices],
                                physical_outputs=sorted(row.public.physical_outputs)),
                                address=row.endpoint.address, port=row.endpoint.port))
        legacy_binding = revision(dict(identity=asdict(row.public), credential=credential,
                                       address=row.endpoint.address, port=row.endpoint.port))
        root = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(root)
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise ValueError()
            descriptor = os.open("sky-runtime.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                                 0o600, dir_fd=root)
            info = os.fstat(descriptor)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
                raise ValueError()
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(root)
        _RuntimeBinding(directory, binding, legacy_binding=legacy_binding)
        adapter = LaMetricSkyAdapter(config, key_file=credential, state_directory=directory,
                                    transport=transport, end_foreign=end_foreign,
                                    reset_pin=options.get("reset_pin", False), clock=runtime_clock)
        if construction is not None:
            adapter._state.preserve_unreadable = True
            if not adapter._state.trusted:
                construction.note_private("recovery-unreadable")
            if adapter._pin.content_unreadable:
                raise PrivateStateError()
        adapter._binding, adapter._runtime_lock = binding, descriptor
        return adapter
    except PrivateStateError:
        if descriptor is not None:
            os.close(descriptor)
        if construction is not None:
            raise
        # Preserve the older standalone constructor's refusal contract. Only
        # the v3 composition seam consumes the internal containment signal.
        raise AdapterError("bad-request") from None
    except AdapterError:
        if descriptor is not None:
            os.close(descriptor)
        raise
    except Exception:
        if descriptor is not None:
            os.close(descriptor)
        raise AdapterError("bad-request") from None
