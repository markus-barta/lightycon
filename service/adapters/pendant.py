"""Direct two-output MQTT pendant, Interface v2.

Construction is inert. Only start/refresh/tick create a private Paho client;
snapshots never do I/O. See the pendant recovery profile in adapter-interface.md.
No MQTT return value is described as a physical lamp acknowledgement.
"""

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import re
import socket
import stat
import struct
import subprocess
import tempfile
from threading import Condition, Event, RLock, Thread
import time

from .base import (
    AdapterConfig, AdapterError, AdapterSnapshot, ColourFrame, DispatchContext,
    DispatchRecord, DispatchResult, Effects, Layout, LayoutCache, Moment,
    PairingReply, PlaySettings, QuarantineState, ReconciliationSnapshot,
    RouteObservation, Sample, Support, capabilities, connection_truth,
    check_private_json_depth, require_fits, revision,
)
from ..lights import DeviceRef


def _clock():
    return Moment(time.time(), time.monotonic())


# A11: how long another sender's OFF may still be reported back: the 0.7 s
# debounce plus the 2 s window of the correction OFF (contract v3 §11).
FOREIGN_OFF_REPORT_SECONDS = 2.7


def _boot_marker():
    """Value-free clock provenance; unknown boot identity gets no restart credit."""
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip() or None
    except OSError:
        try:
            return subprocess.check_output(["sysctl", "-n", "kern.boottime"],
                                           stderr=subprocess.DEVNULL, timeout=1).decode().strip() or None
        except (OSError, subprocess.SubprocessError):
            return None


def _number(value, low, high):
    return type(value) in (int, float) and math.isfinite(value) and low <= value <= high


def _settings(value):
    if (not isinstance(value, PlaySettings) or not isinstance(value.program, str)
            or not re.fullmatch(r"[a-z0-9-]{1,24}", value.program)
            or any(type(v) is not int or not low <= v <= high for v, low, high in (
                (value.brightness, 1, 100), (value.round, 2, 3600), (value.offset, 0, 359),
                (value.transition, 0, 100)))
            or value.plays not in ("loop", "pingpong")
            or value.direction not in ("forward", "reverse")):
        raise AdapterError("bad-request")


def _colour(value):
    return isinstance(value, Mapping) and (
        set(value) == {"ct"} and type(value["ct"]) is int and 153 <= value["ct"] <= 500
        or set(value) == {"hue", "sat"} and _number(value["hue"], 0, 359.9)
        and round(value["hue"], 1) == value["hue"] and _number(value["sat"], 0, 100)
        and round(value["sat"], 6) == value["sat"])


def _native(colour):
    return (dict(color_temp=colour["ct"]) if "ct" in colour else
            dict(color=dict(hue=colour["hue"], saturation=colour["sat"])))


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError()
        result[key] = value
    return result


def _json(raw):
    value = json.loads(raw, object_pairs_hook=_pairs,
                       parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return value


def _private_read(path, limit):
    """Service-only custody boundary; never use this to inspect deployed secrets."""
    path = Path(path)
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError()
    parent = path.parent.stat(follow_symlinks=False)
    if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid()
            or stat.S_IMODE(parent.st_mode) != 0o700):
        raise ValueError()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
                or not 0 < info.st_size <= limit):
            raise ValueError()
        value = source.read(limit + 1)
        if len(value) > limit:
            raise ValueError()
        return value


@dataclass(frozen=True, repr=False)
class PendantBinding:
    """Private reviewed destination binding, always upper then lower."""
    devices: tuple[DeviceRef, DeviceRef]
    topics: tuple[str, str]
    credential_file: Path
    host: str = "127.0.0.1"
    port: int = 1883

    def __post_init__(self):
        try:
            address = ipaddress.ip_address(self.host)
            valid = (address.version == 4 and type(self.port) is int and 1 <= self.port <= 65535
                     and len(self.devices) == len(self.topics) == 2
                     and len(set(self.devices)) == len(set(self.topics)) == 2
                     and all(isinstance(d, DeviceRef) and d.valid(True) for d in self.devices)
                     and all(isinstance(t, str) and 1 <= len(t.encode("utf-8")) <= 512
                             and not any(c in t for c in ("+", "#", "\0"))
                             and all(t.split("/")) for t in self.topics)
                     and not any(a.startswith(b + "/") for a in self.topics for b in self.topics if a != b))
            if not valid:
                raise ValueError()
        except Exception:
            raise AdapterError("bad-request") from None


@dataclass(frozen=True)
class Z2MRecoveryProfile:
    """Finite private deployment attestation, NOT guessed vendor defaults.

    get_device_reads attests the installed converters read all required fields
    from the device and that optimistic/cache/retained reports cannot satisfy a
    read. A profile without that evidence is ineligible for relaxation.
    """
    version: str
    broker_queue: float
    admission_queue: float
    attempts: int
    attempt_timeout: float
    retry_backoff: float
    deferred: float
    device_allowance: float
    get_device_reads: bool
    colour_preserves_power: bool
    report_delay: float
    hue_tolerance: float
    saturation_tolerance: float
    brightness_tolerance: int
    mired_tolerance: int
    optimistic: bool = False
    cache_state: bool = False

    def __post_init__(self):
        if (self.version != "z2m-direct-v1" or type(self.attempts) is not int
                or not 1 <= self.attempts <= 10
                or any(not _number(v, 0, 3600) for v in (
                    self.broker_queue, self.admission_queue, self.attempt_timeout,
                    self.retry_backoff, self.deferred, self.device_allowance))
                or self.attempt_timeout <= 0 or self.device_allowance < 5
                or self.get_device_reads is not True or self.optimistic is not False
                or self.cache_state is not False or self.colour_preserves_power is not True
                or not _number(self.report_delay, 0, 60)
                or not _number(self.hue_tolerance, 0, 5)
                or not _number(self.saturation_tolerance, 0, 5)
                or any(type(v) is not int or not 0 <= v <= 5 for v in (
                    self.brightness_tolerance, self.mired_tolerance))):
            raise AdapterError("unsupported")

    def window(self, transition):
        return (self.broker_queue + self.admission_queue + self.attempts * self.attempt_timeout
                + (self.attempts - 1) * self.retry_backoff + self.deferred
                + transition + self.device_allowance)


class PendantRecoveryFile:
    """Private atomic recovery store. Missing files fail closed on normal startup.

    The operator/runtime creates an initial empty object during commissioning;
    this class never repairs missing/corrupt state or reuses another binding.
    """
    def __init__(self, path):
        self._path = Path(path)

    def __repr__(self):
        return "<PendantRecoveryFile>"

    def load(self):
        raw = _private_read(self._path, 131072)
        check_private_json_depth(raw)
        return _json(raw)

    def save(self, value, *, deadline, is_current):
        """Use a process-local OS-monotonic deadline, never persisted in the journal."""
        if time.monotonic() >= deadline or not is_current():
            return False
        self.load()  # custody of target and parent, before replacement
        raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
        if len(raw) > 131072:
            return False
        fd, temporary = tempfile.mkstemp(prefix=".pendant-recovery-", dir=self._path.parent)
        # A failed private temporary is retained as evidence, never deleted here.
        with os.fdopen(fd, "wb") as target:
            os.fchmod(target.fileno(), 0o600)
            target.write(raw)
            target.flush()
            os.fsync(target.fileno())
        if time.monotonic() >= deadline or not is_current():
            return False
        os.replace(temporary, self._path)
        directory = os.open(self._path.parent, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return time.monotonic() < deadline and is_current() is True


@dataclass(frozen=True)
class Capture:
    light: str
    operation: str
    at: float
    points: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ForeignSummary:
    """Bounded private notification using v2's state and colour predicate."""
    lamp: str
    state: str | None
    colour: bool
    arrived: float
    detection_sequence: int = field(default=0, compare=False, repr=False)

    def __post_init__(self):
        if (self.lamp not in ("up", "down") or self.state not in (None, "ON", "OFF", "TOGGLE")
                or type(self.colour) is not bool or not _number(self.arrived, 0, 1e20)):
            raise AdapterError("bad-request")


@dataclass(frozen=True, slots=True)
class OffReport:
    """Private A11 detection, distinct from a person's debounced /set."""
    lamp: str
    arrived: float
    detection_sequence: int = field(default=0, compare=False, repr=False)

    def __post_init__(self):
        if self.lamp not in ("up", "down") or not _number(self.arrived, 0, 1e20):
            raise AdapterError("bad-request")


@dataclass(frozen=True, slots=True)
class StateReport:
    """Passive no-profile evidence for an already pending correction."""
    lamp: str
    state: str
    arrived: float

    def __post_init__(self):
        if (self.lamp not in ("up", "down") or self.state not in ("ON", "OFF")
                or not _number(self.arrived, 0, 1e20)):
            raise AdapterError("bad-request")


def _foreign_summary(lamp, suffix, payload, arrived) -> ForeignSummary:
    # Share v2's state/colour normalization, including its 4096-byte bound and
    # opaque-command fence. Brightness alone does not select a colour.
    from ..farbspiel import foreign_summary
    state, colour = foreign_summary(suffix, payload)
    return ForeignSummary(lamp, state, colour, arrived)


class PendantAdapter:
    """One direct pair, one permit, no retries and no transport fallback.

    mqtt_module and recovery_store are injected for isolated tests. Constructor
    performs no credential access, imports Paho lazily, and starts no threads.
    """
    def __init__(self, config, binding, *, clock=None, mqtt_module=None,
                 recovery_store=None, recovery_profile=None, on_foreign=lambda: None,
                 on_foreign_summary=lambda summary: None):
        if (not isinstance(config, AdapterConfig) or config.adapter != "pendant"
                or config.mode != "direct" or config.fallback
                or not isinstance(binding, PendantBinding)):
            raise AdapterError("bad-request")
        self.config, self.clock = config, clock or _clock
        self._binding, self._mqtt_module = binding, mqtt_module
        self._store, self._profile, self._on_foreign = recovery_store, recovery_profile, on_foreign
        self._on_foreign_summary = on_foreign_summary
        self._lock, self._journal_lock = RLock(), RLock()
        self._lane = Condition()
        self._busy = False
        self._ticket = self._latest = self._look = 0
        self._generation = self._ordinal = self._epoch = 0
        self._operation_generation = 0
        self._obs = RouteObservation(selected="direct")
        # OPS-1086: every sign that the lamps changed other than through our
        # running programme raises _disturbed. Beside it, its value at the
        # current health reading, and the reading that one replaced, likewise.
        self._disturbed = self._health_count = 0
        self._health_before = None, 0
        self._client = self._sub_mid = None
        self._submitting = False
        self._early_suback = None
        self._suback = Event()
        self._ready = False
        self._mqtt_unsupported = False
        self._credential_warning = False
        self._validation_refused = False
        self._closed = False
        self._socket_closed = True
        self._socket_linger = False
        self._tainted = False
        self._drain = None
        self._records = []
        self._quarantine = self._reconciliation = None
        self._layout = self._receipt = self._sent = None
        self._owned = False
        self._foreign_sequence = self._foreign_frame_pending = 0
        self._owned_brightness = None
        self._pending = {}
        self._no_profile_hold = None
        self._boot = None
        self._recover_after = math.inf
        self._read_started = None
        self._reports = {}
        self._report_times = {}
        self._k = 0
        self._last_suspicion = None
        self._suspicion_mono = None
        self._clearance = []
        self._monitor_until = {}
        self._incidents = []
        self._current_intent = None
        self._intent_at = -math.inf
        self._own_off_until = dict(up=-math.inf, down=-math.inf)
        # A11: when another sender's latest OFF arrived. Its late report must
        # not end a run started after that command (OPS-1085).
        self._foreign_off_at = dict(up=-math.inf, down=-math.inf)
        self._retire_job = None
        self._journal_loaded = self._journal_failed = False
        self._journal_untrusted = False
        self._store_job = None
        self._store_error = None
        self._last_animation = self._last_look = self._last_warm = -math.inf
        self._last_refresh = -math.inf
        self._lamps = dict(up="unknown", down="unknown")
        self.events = []  # bounded, value-free fixture/diagnostic events

    def __repr__(self):
        return "<PendantAdapter>"

    @property
    def verified_direct(self):
        return True

    def set_on_foreign(self, callback):
        """Private runtime wiring, before the scheduler starts (no transport I/O)."""
        if not callable(callback):
            raise AdapterError("bad-request")
        with self._lock:
            self._on_foreign = callback

    def set_on_foreign_summary(self, callback: Callable[[ForeignSummary | OffReport | StateReport], None]):
        """Wire bounded foreign detections alongside zero-argument cancellation."""
        if not callable(callback):
            raise AdapterError("bad-request")
        with self._lock:
            self._on_foreign_summary = callback

    def _event(self, operation, points=()):
        self.events[:] = (self.events + [Capture(self.config.light, operation, self.clock().mono, points)])[-128:]

    def _result(self, outcome="accepted", **kwargs):
        with self._lock:
            return DispatchResult(outcome, quarantine_epoch=self._quarantine.epoch if self._quarantine else None,
                                  **kwargs)

    def _check(self, context, generation=None):
        if (not isinstance(context, DispatchContext) or not _number(context.deadline, 0, float("1e20"))
                or self.clock().mono >= context.deadline or context.is_current() is not True
                or generation is not None and generation != self._generation or self._closed):
            raise AdapterError("deadline-exceeded")

    def _cancel(self, *, keep_ownership=False, own=False):
        self._generation += 1
        self._disturbed += not own
        self._receipt = self._sent = None
        if not keep_ownership or self._profile is not None:
            self._owned = False
            self._foreign_frame_pending = 0
            self._owned_brightness = None

    def _foreign(self, summary: ForeignSummary | OffReport | None = None):
        with self._lock:
            # Keep fencing a burst after its first detection drops ownership.
            # Idle detections still get an acknowledgement token, never a fence.
            owned = self._owned or bool(self._foreign_frame_pending)
            self._cancel()
            if self._profile is None and summary is not None:
                self._foreign_sequence += 1
                summary = replace(summary, detection_sequence=self._foreign_sequence)
                if owned:
                    self._foreign_frame_pending = self._foreign_sequence
            callback = self._on_foreign
            notify = self._on_foreign_summary
        if summary is not None:
            try:
                notify(summary)
            except Exception:
                pass  # a summary consumer cannot suppress existing cancellation
        try:
            callback()  # controller records foreign/none only if running; never sends a look
        except Exception:
            pass
        with self._lane:
            self._lane.notify_all()

    def acknowledge_foreign_detection(self, sequence):
        """Release only the merged detection; a newer notification keeps its fence."""
        with self._lock:
            if sequence == self._foreign_frame_pending:
                self._foreign_frame_pending = 0

    def observe(self):
        with self._lock:
            return replace(self._obs, ambiguous=self._quarantine is not None)

    def snapshot(self):
        with self._lock:
            return deepcopy(AdapterSnapshot(self.observe(), self._generation, self._quarantine,
                                            self._reconciliation, tuple(self._records)))

    def _observe_at(self, at):
        """Health as a request saw it that captured its time before this check.

        A renewal can land in between; its reading is newer than the request.
        The reading it replaced then still counts, for its own 30 seconds, but
        only if nothing at all happened since that reading was taken: no other
        sender's command, no device report but a running programme's own ON, no
        loss or return, no cancellation and no look. Otherwise the request stays
        refused, so that it cannot light lamps somebody turned off (OPS-1086).
        """
        obs = self.observe()
        reading, count = self._health_before
        if obs.direct_health is not None and obs.direct_health > at.mono and count == self._disturbed:
            obs = replace(obs, direct_health=reading)
        return obs

    def truth(self, *, at=None):
        with self._lock:
            at = at or self.clock()
            return connection_truth(self.config, self._observe_at(at), at)

    def owner_intent_truth(self, *, at=None):
        """Pure A10 admission only. The full-state dispatch performs clearance."""
        with self._lock:
            at = at or self.clock()
            obs = self._observe_at(at)
            if self._no_profile_recoverable(at):
                obs = replace(obs, ambiguous=False)
            return connection_truth(self.config, obs, at)

    def capabilities(self, *, at=None):
        return capabilities(self.config, self.truth(at=at), Support(), False, False)

    def read_layout(self, *, at=None):
        with self._lock:
            if self.config.listed_only:
                return Layout("unsupported", reason="listed-only")
            if not self._obs.direct_paired:
                return Layout("unavailable", reason="not-paired")
            return deepcopy(self._layout.read(at or self.clock()) if self._layout else
                            Layout("unavailable", reason="device-unreachable"))

    def read_effects(self, *, at=None):
        return Effects("unsupported", reason="listed-only" if self.config.listed_only else "not-supported")

    def effect_list_valid(self, *, at):
        return False

    def read_frame(self):
        raise AdapterError("unsupported")

    def pendant_snapshot(self):
        """Private controller projection; PendantSent, never a generic frame detail."""
        with self._lock:
            return dict(mqtt="connected" if self._ready else "disconnected",
                        lamps=dict(self._lamps), sent=deepcopy(self._sent))

    def recent_output(self, arrived):
        """V2's one-second OFF fence, including a handoff during arrival."""
        with self._lock:
            return arrived - max(self._last_animation, self._last_warm) < 1

    def pairing_status(self):
        return self.observe().direct_paired

    def connection_refusal(self, *, mode, fallback):
        if self.config.listed_only:
            return "listed-only"
        if mode not in ("direct", "home-assistant") or type(fallback) is not bool:
            return "bad-request"
        return "ha-unbound" if mode == "home-assistant" or fallback else None

    def configure_connection(self, *, mode, fallback):
        with self._lock:
            word = self.connection_refusal(mode=mode, fallback=fallback)
            if word:
                return self._result("not-sent", error=word)
            self.config = replace(self.config, mode=mode, fallback=fallback)
            return self._result()

    def clear_frame(self, *, keep_ownership=False):
        with self._lock:
            if self.config.listed_only:
                return self._result("not-sent", error="listed-only")
            self._receipt = self._sent = None
            if not keep_ownership or self._profile is not None:
                self._owned = False
                self._foreign_frame_pending = 0
            return self._result()

    def cancel(self, *, keep_ownership=False):
        with self._lock:
            if self.config.listed_only:
                return self._result("not-sent", error="listed-only")
            # The controller ends or replans its own run, often for the very
            # request whose check follows. What somebody changed counts itself.
            self._cancel(keep_ownership=keep_ownership, own=True)
            return self._result(cancelled=True)

    def frame_handoff(self, *, cancel=False):
        """Invalidate a continuing run's frame without an A11 ownership gap.

        Only existing no-profile ownership survives. Stops, foreign changes,
        failures and new Starts retain the ordinary cancellation boundary.
        """
        method = self.cancel if cancel else self.clear_frame
        return method(keep_ownership=True) if self._profile is None else method()

    def publish_frame(self, frame, *, context=None):
        with self._lock:
            if self.config.listed_only:
                return self._result("not-sent", error="listed-only")
            try:
                self._check(context)
                if self._receipt is None or not isinstance(frame, dict) or set(frame) != {"sent", "samples"}:
                    raise AdapterError("bad-request")
                candidate, original = deepcopy(frame), deepcopy(self._receipt)
                program = candidate["sent"].get("program")
                if not isinstance(program, str) or not re.fullmatch(r"[a-z0-9-]{1,24}", program):
                    raise AdapterError("bad-request")
                candidate["sent"]["program"] = original["sent"]["program"]
                candidate["sent"]["frame"] = original["sent"]["frame"]
                if candidate != original:
                    raise AdapterError("bad-request")
                candidate["sent"]["program"] = program
                sent = dict(candidate["sent"])
                sent.pop("frame")
                candidate["sent"]["frame"] = revision(dict(sent=sent, samples=candidate["samples"]))
                require_fits(candidate)
                self._receipt = candidate
                self._sent["program"] = program
                return self._result(frame=deepcopy(candidate))
            except AdapterError as error:
                return self._result("not-sent", error=error.word)
            except Exception:
                return self._result("not-sent", error="internal")

    def _journal(self):
        value = dict(version=1, binding=revision([self._binding.host, self._binding.port,
                    [d.public() for d in self._binding.devices], self._binding.topics,
                    asdict(self._profile) if self._profile else None]), ordinal=self._ordinal,
                    epoch=self._epoch, pending=deepcopy(self._pending), quarantined=self._quarantine is not None,
                    k=self._k, last_suspicion=self._last_suspicion, clearance=deepcopy(self._clearance),
                    incidents=deepcopy(self._incidents))
        if self._profile is None:
            self._checkpoint_hold()
            value["no_profile_hold"] = deepcopy(self._no_profile_hold)
        return value

    def _hold_remaining(self, at):
        hold = self._no_profile_hold
        if hold is None:
            return math.inf
        # Both clocks must advance. Neither a forward wall jump nor a backwards
        # correction can consume more than the actual monotonic interval.
        elapsed = max(0, min(at.wall - hold["wall"], at.mono - hold["mono"]))
        return max(0, hold["remaining"] - elapsed)

    def _checkpoint_hold(self):
        if self._no_profile_hold is not None:
            at = self.clock()
            self._no_profile_hold.update(remaining=self._hold_remaining(at), wall=at.wall, mono=at.mono)

    def _no_profile_recoverable(self, at):
        return (self._profile is None and self._quarantine is not None
                and not self._journal_failed and self._drain is None
                and not self._tainted and self._hold_remaining(at) == 0)

    def _store_call(self, method, value=None, *, context=None):
        """One bounded private storage job; a timed-out save cannot be overtaken.

        A late pre-send marker is conservative: no publish followed its timeout.
        The retained daemon owns only private storage, never a transport/write.
        """
        context = context or DispatchContext(self.clock().mono + 3, lambda: True)
        self._check(context)
        with self._lock:
            previous = self._store_job
            if previous is not None and not previous["done"].is_set():
                raise AdapterError("deadline-exceeded")
            job = dict(done=Event(), cancel=Event(), result=None, failed=False)
            self._store_job = job
        expires = time.monotonic() + max(0, context.deadline - self.clock().mono)
        def current():
            try:
                return (not job["cancel"].is_set() and time.monotonic() < expires
                        and self.clock().mono < context.deadline and context.is_current() is True)
            except Exception:
                return False
        def work():
            try:
                if self._store is None:
                    raise ValueError()
                job["result"] = self._store.load() if method == "load" else self._store.save(
                    # The store uses the OS clock; current() also fences the
                    # original adapter-clock deadline and generation.
                    value, deadline=expires, is_current=current)
            except Exception:
                job["failed"] = True
            finally:
                job["done"].set()
        Thread(target=work, daemon=True, name="pendant-storage").start()
        try:
            while not job["done"].is_set():
                self._check(context)
                if time.monotonic() >= expires:
                    raise AdapterError("deadline-exceeded")
                job["done"].wait(min(.01, max(0, expires - time.monotonic())))
            self._check(context)
        except Exception:
            job["cancel"].set()
            raise
        if job["failed"]:
            raise AdapterError("internal")
        return job["result"]

    def _load(self, context=None):
        if self._journal_loaded:
            return
        self._journal_loaded = True
        try:
            value = self._store_call("load", context=context)
            if self._profile is None:
                self._boot = _boot_marker()
            if value == {}:  # explicit commissioning empty file/store
                return
            # Pre-A10 journals remain valid, but have no trustworthy window.
            if self._profile is None and isinstance(value, dict) and "no_profile_hold" not in value:
                value = dict(value, no_profile_hold=None)
            if (not isinstance(value, dict) or value.keys() != self._journal().keys()
                    or value["version"] != 1 or type(value["version"]) is not int
                    or value["binding"] != self._journal()["binding"]
                    or any(type(value[k]) is not int or not 0 <= value[k] <= 2**53 - 1
                           for k in ("ordinal", "epoch", "k"))
                    or type(value["quarantined"]) is not bool
                    or not isinstance(value["pending"], dict) or len(value["pending"]) > 129
                    or value["last_suspicion"] is not None and not _number(value["last_suspicion"], 0, 253402300800)):
                raise ValueError()
            for key, item in value["pending"].items():
                if (not isinstance(key, str) or not key.isdecimal() or int(key) > value["ordinal"]
                        or not isinstance(item, dict) or set(item) != {"payloads", "monitor"}
                        or type(item["monitor"]) is not bool
                        or not self._valid_payloads(item["payloads"])):
                    raise ValueError()
            clearance = value["clearance"]
            if not isinstance(clearance, list) or len(clearance) > 128:
                raise ValueError()
            for entry in clearance:
                if (not isinstance(entry, dict)
                        or set(entry) != {"until", "epoch", "commands", "baseline", "consumed"}
                        or not _number(entry["until"], 0, 253402300800)
                        or type(entry["epoch"]) is not int or not 1 <= entry["epoch"] <= value["epoch"]
                        or not self._valid_payloads(entry["commands"])
                        or not isinstance(entry["baseline"], dict)
                        or set(entry["baseline"]) != {"up", "down"}
                        or any(not self._valid_state(s) for s in entry["baseline"].values())
                        or type(entry["consumed"]) is not bool):
                    raise ValueError()
            if not isinstance(value["incidents"], list) or len(value["incidents"]) > 32:
                raise ValueError()
            for entry in value["incidents"]:
                if (not isinstance(entry, dict) or set(entry) != {"code", "light", "k", "epoch"}
                        or entry["code"] != "suspected-late-write" or entry["light"] != self.config.light
                        or any(type(entry[k]) is not int or not 1 <= entry[k] <= 2**53 - 1 for k in ("k", "epoch"))):
                    raise ValueError()
            hold = value.get("no_profile_hold")
            if self._profile is None and hold is not None:
                if (not isinstance(hold, dict) or set(hold) != {"started", "wall", "mono", "boot", "remaining"}
                        or any(not _number(hold[k], 0, 253402300800) for k in ("started", "wall", "mono"))
                        or not _number(hold["remaining"], 0, 600)
                        or hold["boot"] is not None and (not isinstance(hold["boot"], str)
                            or not 1 <= len(hold["boot"]) <= 128)
                        or not (value["pending"] or value["quarantined"])):
                    raise ValueError()
            self._ordinal, self._epoch, self._k = value["ordinal"], value["epoch"], value["k"]
            self._pending, self._clearance = deepcopy(value["pending"]), deepcopy(clearance)
            self._incidents = deepcopy(value["incidents"])
            # Conservative full diagnostic coverage with a fresh process clock.
            self._monitor_until = {c["epoch"]: self.clock().mono + 600 for c in clearance}
            self._last_suspicion = value["last_suspicion"]
            if self._last_suspicion is not None:
                # Never reuse a previous process's monotonic clock or trust a wall jump.
                self._last_suspicion = self.clock().wall
                self._suspicion_mono = self.clock().mono
            if self._pending or value["quarantined"]:
                self._quarantine_now()
                self._recover_after = self.clock().mono + self._window()
                if self._profile is None and hold is not None:
                    at = self.clock()
                    self._no_profile_hold = deepcopy(hold)
                    # A monotonic reading is reusable only on the same proven
                    # boot. Across reboot/unknown clocks retain the last durable
                    # remaining duration; downtime never clears the hold early.
                    same_boot = self._boot is not None and hold["boot"] == self._boot and at.mono >= hold["mono"]
                    remaining = self._hold_remaining(at) if same_boot else hold["remaining"]
                    self._no_profile_hold.update(remaining=remaining, wall=at.wall, mono=at.mono, boot=self._boot)
        except Exception:
            self._journal_failed = self._journal_untrusted = True
            logging.getLogger(__name__).warning("v3-private-state-refused light=%s reason=recovery-unreadable", self.config.light)
            self._quarantine_now()

    def _save(self, context=None, *, value=None):
        if self._journal_untrusted:
            return False
        with self._journal_lock:
            with self._lock:
                value = self._journal() if value is None else value
            try:
                self._store_error = None
                saved = self._store_call("save", value, context=context) is True
            except AdapterError as error:
                self._store_error = error.word
                saved = False
            except Exception:
                saved = False
            with self._lock:
                self._journal_failed = not saved
            return saved

    def _window(self):
        if self._profile is None:
            return math.inf
        transition = max((p.get("transition", 0) for item in self._pending.values()
                          for p in item["payloads"] if p is not None), default=0)
        normal = self._profile.window(transition)
        return max(normal, min(2 ** min(self._k, 20) * normal, 600))

    def _quarantine_now(self):
        self._recover_after = math.inf
        if self._profile is None:
            at = self.clock()
            self._no_profile_hold = dict(started=at.wall, wall=at.wall, mono=at.mono,
                                         boot=self._boot, remaining=600)
        self._epoch += 1
        self._quarantine = QuarantineState(self._epoch, "direct", ("up", "down"),
                                           tuple(int(k) for k in self._pending) or (self._ordinal,),
                                           self._journal()["binding"])
        self._read_started, self._reports = None, {}
        self._report_times = {}
        self._cancel()

    def _on_socket_open(self, client, userdata, sock):
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            with self._lock:
                rejected = client is not self._client or self._tainted or self._closed
                if not rejected:
                    self._socket_linger, self._socket_closed = True, False
            if rejected:
                sock.close()
                client.disconnect()
                return
        except Exception:
            with self._lock:
                self._tainted = True
            try:
                sock.close()
                client.disconnect()
            except Exception:
                pass
            self._on_disconnect(client, None, None, None, None)

    def _on_connect(self, client, userdata, flags, reason, properties):
        with self._lock:
            rejected = client is not self._client or self._tainted or self._closed
            if not rejected:
                self._ready, self._sub_mid = False, None
                self._obs = replace(self._obs, checked_at=self.clock().wall, direct_health=None)
                if getattr(reason, "value", reason) != 0:
                    if getattr(reason, "value", reason) in (4, 5, 0x86, 0x87):
                        self._validation_refused = True
                        self._obs = replace(self._obs, direct_paired=False)
                    return
                self._validation_refused = False
                if getattr(properties, "WildcardSubscriptionAvailable", 1) == 0:
                    self._validation_refused = True
                    self._obs = replace(self._obs, direct_paired=False)
                    return
        if rejected:
            client.disconnect()
            return
        self._subscribe(client)

    def _subscribe(self, client):
        """SUBACK is a real broker health observation, unlike is_connected()."""
        with self._lock:
            self._submitting, self._early_suback = True, None
            self._suback.clear()
        try:
            # First four retain the producer's order; state reports add two
            # passive subscriptions for the reviewed recovery evidence path.
            subscriptions = [(base + suffix, self._options) for base in self._binding.topics
                             for suffix in ("/set/#", "/availability")]
            subscriptions += [(base, self._options) for base in self._binding.topics]
            rc, mid = client.subscribe(subscriptions)
            with self._lock:
                self._submitting = False
                early = self._early_suback
                if client is self._client and not self._tainted and rc == 0:
                    self._sub_mid = mid
            if early and rc == 0 and early[0] == mid:
                self._on_subscribe(client, None, mid, early[1], None)
        except Exception:
            with self._lock:
                self._submitting = False

    def _on_subscribe(self, client, userdata, mid, reasons, properties):
        with self._lock:
            if client is not self._client or self._tainted:
                return
            if self._submitting:
                self._early_suback = (mid, list(reasons[:7]) if isinstance(reasons, (list, tuple)) else [])
                return
            if mid != self._sub_mid:
                return
            self._sub_mid = None
            valid = (isinstance(reasons, (list, tuple)) and len(reasons) == 6
                     and all(type(getattr(r, "value", r)) is int and getattr(r, "value", r) == 0 for r in reasons))
            self._ready = valid
            self._validation_refused = not valid
            if "offline" in self._lamps.values():
                self._disturbed += 1  # the broker answers, but a lamp is gone
            self._health_before = self._obs.direct_health, self._health_count
            self._health_count = self._disturbed
            self._obs = replace(self._obs, direct_paired=valid, checked_at=self.clock().wall,
                                direct_health=self.clock().mono if valid else None)
            if not valid:
                self._cancel()
            self._suback.set()

    def _on_disconnect(self, client, userdata, flags=None, reason=None, properties=None):
        with self._lock:
            if client is not self._client:
                return
            self._ready, self._sub_mid = False, None
            self._lamps = dict(up="unknown", down="unknown")
            self._obs = replace(self._obs, direct_health=None, checked_at=self.clock().wall)
            self._read_started, self._reports, self._report_times = None, {}, {}
            self._cancel()
            # An object with an unretired handoff is never reconnected/reused.
            if self._pending:
                self._tainted = True
        if self._tainted and not self._closed:
            try:
                client.disconnect()  # stop Paho's automatic reconnect state machine
            except Exception:
                pass
        # Connectivity loss pauses the controller's run, as in v2. Fence queued
        # work and repaint on reconnect; it is not evidence of a foreign command.
        with self._lane:
            self._lane.notify_all()

    @staticmethod
    def _report(payload):
        value = _json(payload)
        if (not isinstance(value, dict) or value.get("state") not in ("ON", "OFF")
                or type(value.get("brightness")) is not int or not 0 <= value["brightness"] <= 254):
            raise ValueError()
        mode = value.get("color_mode")
        if mode == "color_temp" and type(value.get("color_temp")) is int and 153 <= value["color_temp"] <= 500:
            colour = dict(ct=value["color_temp"])
        elif mode == "hs" and isinstance(value.get("color"), dict):
            raw = value["color"]
            if not _number(raw.get("hue"), 0, 360) or not _number(raw.get("saturation"), 0, 100):
                raise ValueError()
            colour = dict(hue=round(raw["hue"], 1) % 360, sat=round(raw["saturation"], 6))
        else:
            raise ValueError()
        return dict(state=value["state"], brightness=value["brightness"], colour=colour)

    @staticmethod
    def _reports_on(payload):
        try:
            return len(payload) <= 4096 and _json(payload)["state"] == "ON"
        except Exception:
            return False

    @staticmethod
    def _valid_state(value):
        return (isinstance(value, dict) and set(value) == {"state", "brightness", "colour"}
                and value["state"] in ("ON", "OFF") and type(value["brightness"]) is int
                and 0 <= value["brightness"] <= 254 and _colour(value["colour"]))

    def _on_message(self, client, userdata, message):
        with self._lock:
            if client is not self._client or not self._ready or self._tainted or self._closed:
                return
        try:
            topic, payload = message.topic, message.payload
            for lamp, base in zip(("up", "down"), self._binding.topics):
                if topic == base + "/availability":
                    if len(payload) > 4096:
                        return
                    text = payload.decode("utf-8").strip()
                    state = text if text in ("online", "offline") else _json(text).get("state")
                    if state in ("online", "offline"):
                        with self._lock:
                            if state != self._lamps[lamp]:
                                self._disturbed += 1  # a return counts like the loss
                            self._lamps[lamp] = state
                            if state == "offline":
                                self._obs = replace(self._obs, direct_health=None)
                                self._read_started, self._reports, self._report_times = None, {}, {}
                            if state == "offline":
                                self._cancel()  # pause/repaint, without a foreign end
                    return
                root = base + "/set"
                if (topic == root or topic.startswith(root + "/")) and not message.retain:
                    arrived = self.clock().mono
                    summary = _foreign_summary(lamp, topic[len(root):].lstrip("/"), payload, arrived)
                    if summary.state in ("OFF", "TOGGLE"):
                        with self._lock:
                            self._foreign_off_at[lamp] = arrived
                    self._foreign(summary)  # opaque commands still cancel, without a guessed look
                    return
                if topic == base and not message.retain:
                    with self._lock:
                        # Our running programme makes its lamps report ON. Any
                        # other report may be the wall switch or a remote.
                        if not (self._owned and self._reports_on(payload)):
                            self._disturbed += 1
                    if len(payload) > 4096:
                        return
                    if self._profile is None:
                        value = _json(payload)
                        if isinstance(value, dict) and value.get("state") in ("ON", "OFF"):
                            emit = None
                            with self._lock:
                                arrived = self.clock().mono
                                if value["state"] == "OFF":
                                    if arrived <= self._own_off_until[lamp]:
                                        return
                                    # A late report of an earlier OFF stays passive
                                    # evidence below; it never ends the next run.
                                    if (self._owned and arrived
                                            > self._foreign_off_at[lamp] + FOREIGN_OFF_REPORT_SECONDS):
                                        emit = OffReport(lamp, arrived)
                            if emit is not None:
                                self._foreign(emit)
                                return
                            # A /set has already cancelled ownership. Reports
                            # can still settle its one-shot correction, without
                            # cancelling idle work or claiming another end.
                            self._on_foreign_summary(StateReport(lamp, value["state"], arrived))
                        return
                    self._observe_state(lamp, self._report(payload))
                    return
        except Exception:
            pass  # fixed, silent boundary; never log raw topics/payloads/exceptions

    def _observe_state(self, lamp, state):
        suspicion = divergence = False
        # Serialize epoch changes and their durable markers with reconciliation
        # retirement. Snapshot locks never span storage work.
        with self._journal_lock:
            with self._lock:
                if self._read_started is not None and self.clock().mono >= self._read_started:
                    self._reports[lamp] = state
                    self._report_times[lamp] = self.clock().mono
                for clearance in self._clearance:
                    if self.clock().mono > self._monitor_until.get(clearance["epoch"], -1):
                        continue
                    old = clearance["baseline"].get(lamp)
                    command = clearance["commands"][("up", "down").index(lamp)]
                    current = self._current_intent[("up", "down").index(lamp)] if self._current_intent else None
                    if (old != state and not clearance["consumed"] and self._matches(command, state)
                            and (current is None or not self._matches(current, state))):
                        clearance["consumed"] = True
                        self._k = min(self._k + 1, 2**53 - 1)
                        self._last_suspicion = self.clock().wall
                        self._suspicion_mono = self.clock().mono
                        self._ordinal += 1
                        self._pending[str(self._ordinal)] = dict(payloads=deepcopy(clearance["commands"]), monitor=False)
                        self._quarantine_now()
                        self._recover_after = self.clock().mono + self._window()
                        self._incidents = (self._incidents + [dict(code="suspected-late-write",
                            light=self.config.light, k=self._k, epoch=self._epoch)])[-32:]
                        suspicion = True
                    clearance["baseline"][lamp] = state
                if self._profile and self._owned:
                    command = self._current_intent[("up", "down").index(lamp)]
                    settled = self.clock().mono > (self._intent_at + command["transition"] + self._profile.report_delay)
                    # A preceding accepted Off can report after Start. Correlate
                    # it through that Off's transition plus reviewed report lag.
                    own_off = (state["state"] == "OFF"
                               and self.clock().mono <= self._own_off_until[lamp])
                    divergence = not own_off and (state["state"] == "OFF"
                                  or settled and not self._matches(command, state))
            if suspicion:
                self._save()
        if suspicion:
            logging.getLogger(__name__).warning("pendant.suspected-late-write light=%s k=%d",
                                                self.config.light, self._k)
        if suspicion or divergence:
            self._foreign()

    def _matches(self, command, state):
        if command is None:
            return False
        if "state" in command and command["state"] != state["state"]:
            return False
        if command.get("state") == "OFF":
            return True
        expected = (dict(ct=command["color_temp"]) if "color_temp" in command else
                    dict(hue=command["color"]["hue"], sat=command["color"]["saturation"]))
        profile = self._profile
        if "brightness" in command and abs(command["brightness"] - state["brightness"]) > (profile.brightness_tolerance if profile else 0):
            return False
        actual = state["colour"]
        if set(expected) != set(actual):
            return False
        if "ct" in expected:
            return abs(expected["ct"] - actual["ct"]) <= (profile.mired_tolerance if profile else 0)
        hue_error = abs((expected["hue"] - actual["hue"] + 180) % 360 - 180)
        return (hue_error <= (profile.hue_tolerance if profile else 0)
                and abs(expected["sat"] - actual["sat"]) <= (profile.saturation_tolerance if profile else 0))

    def _start(self, context):
        self._check(context)
        self._load(context)
        if self._mqtt_unsupported:
            raise AdapterError("unsupported")
        if self._client is not None:
            return
        # Real credential values live only in these locals and Paho's private
        # auth state. Exceptions/repr/snapshots never carry the material.
        check = None
        try:
            raw = _private_read(self._binding.credential_file, 16384)
        except FileNotFoundError:
            check = "missing"
        except Exception:
            check = "custody"
        if check is None:
            try:
                from ..farbspiel import credentials
                auth = credentials(raw.decode("utf-8"), self._binding.host, log_invalid=False)
            except Exception:
                check = "parse"
        if check is not None:
            with self._lock:
                self._obs = replace(self._obs, direct_paired=False, direct_health=None,
                                    checked_at=self.clock().wall)
                warn = not self._credential_warning
                self._credential_warning = True
            # One fixed warning per failure episode; retries stay quiet until
            # a privately repaired credential parses successfully.
            if warn:
                logging.getLogger(__name__).warning("pendant.not-paired check=%s", check)
            # Outside the handlers: no private exception remains chained.
            raise AdapterError("not-paired") from None
        with self._lock:
            self._credential_warning = False
        try:
            mqtt = self._mqtt_module
            if mqtt is None:
                import paho.mqtt as package
                import paho.mqtt.client as mqtt
                # Reviewed 2.1.0/2.2.0: socks=None bypasses proxy lookup;
                # raw socket/linger lifecycle, QoS-0 queue/loss receipts, v2
                # callback order, noLocal, reconnect delays, log suppression
                # and loop-thread retirement preserve the recovery profile.
                reviewed = package.__version__ in {"2.1.0", "2.2.0"}
                if not reviewed or mqtt.socks is not None:
                    with self._lock:
                        self._mqtt_unsupported = True
                        self._obs = replace(self._obs, supported=False, direct_health=None,
                                            checked_at=self.clock().wall)
                    # Sticky for this adapter start: scheduler retries do not
                    # flood the journal or expose raw dependency/config values.
                    logging.getLogger(__name__).warning("pendant.unsupported-mqtt-library version-class=%s",
                                                        "reviewed" if reviewed else "other")
                    raise AdapterError("unsupported")
            client = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                                 protocol=mqtt.MQTTv5, reconnect_on_failure=True)
            client.suppress_exceptions = True
            client.disable_logger()
            client.max_queued_messages_set(2)
            client.reconnect_delay_set(min_delay=1, max_delay=2)
            client.username_pw_set(auth[1], auth[2])
            self._options = mqtt.SubscribeOptions(qos=0, noLocal=True)
            client.on_connect, client.on_subscribe = self._on_connect, self._on_subscribe
            client.on_disconnect, client.on_message = self._on_disconnect, self._on_message
            client.on_socket_open = self._on_socket_open
            self._check(context)
            with self._lock:
                self._client, self._tainted = client, False
                self._socket_closed, self._socket_linger = True, False
            client.connect_async(auth[0], port=self._binding.port, keepalive=30, clean_start=True)
            client.loop_start()
        except AdapterError:
            raise
        except Exception:
            raise AdapterError("device-unreachable") from None

    def _abort(self, *, context=None, wait=True, graceful=False):
        """Retire the entire client, including its private outgoing queue.

        Public Paho API has no discard-one-QoS0-packet primitive. Never mutate
        its private queue or attach a new socket to this object. Only clean
        shutdown uses graceful=True; it supplies no abortive-close evidence.
        """
        with self._lock:
            client = self._client
            self._tainted, self._ready = True, False
            self._obs = replace(self._obs, direct_health=None)
        if client is None:
            return True
        try:
            sock = client.socket()
            if sock is not None and sock.fileno() != -1:
                if graceful:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 0, 0))
                else:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    sock.close()
                    if sock.fileno() != -1:
                        return False
            client.disconnect()
            # Joining Paho's loop may wait for a select/connect operation. It
            # belongs to bounded background retirement, never a timed-out HTTP
            # caller. Tainted socket callbacks fence any concurrent reconnect.
            if not wait:
                return False
            context = context or DispatchContext(self.clock().mono + 3, lambda: True)
            job = self._retire_job
            if job is None or job["client"] is not client:
                job = dict(client=client, done=Event(), failed=False)
                self._retire_job = job
                def stop_loop():
                    try:
                        client.loop_stop()
                    except Exception:
                        job["failed"] = True
                    finally:
                        job["done"].set()
                Thread(target=stop_loop, daemon=True, name="pendant-retirement").start()
            expires = time.monotonic() + max(0, context.deadline - self.clock().mono)
            while not job["done"].is_set():
                if self.clock().mono >= context.deadline or time.monotonic() >= expires:
                    return False
                job["done"].wait(.01)
            if job["failed"]:
                return False
            if client.socket() is not None and client.socket().fileno() != -1:
                return False
            with self._lock:
                self._client = None
                self._socket_closed = True
            return True
        except Exception:
            return False

    def _run(self, context, action, *, output=False, look=False, stop=False, passive=False):
        if self.config.listed_only and not passive:
            return self._result("not-sent", error="listed-only")
        if stop:
            with self._lock:
                self._cancel()
        cancelled = stop
        acquired = False
        with self._lock:
            # A foreign detection can precede this generation capture while
            # its controller notification is still queued. Test that pending
            # stop atomically with admission; later detections are fenced by
            # the captured generation. Continuing handoffs cannot rearm it.
            if self._profile is None and output and not look and self._foreign_frame_pending:
                return self._result("not-sent", error="deadline-exceeded")
            generation = self._generation if not passive else None
        try:
            self._check(context, generation)
            expires = time.monotonic() + max(0, context.deadline - self.clock().mono)
            with self._lane:
                self._ticket += 1
                ticket = self._ticket
                if output:
                    self._latest = ticket
                if look:
                    self._look = ticket
                try:
                    while True:
                        self._check(context, generation)
                        if output and ticket != (self._look if look else self._latest):
                            raise AdapterError("deadline-exceeded")
                        if not self._busy and (look or not self._look):
                            self._busy, acquired = True, True
                            break
                        if passive or time.monotonic() >= expires:
                            raise AdapterError("deadline-exceeded")
                        self._lane.wait(min(.02, max(0, expires - time.monotonic())))
                finally:
                    if look and self._look == ticket:
                        self._look = 0
            self._check(context, generation)
            self._operation_generation = generation
            result = action()
            return replace(result, cancelled=result.cancelled or cancelled)
        except AdapterError as error:
            return self._result("not-sent", error=error.word, cancelled=cancelled)
        except Exception:
            return self._result("not-sent", error="internal", cancelled=cancelled)
        finally:
            if acquired:
                with self._lane:
                    self._busy = False
                    self._lane.notify_all()

    def refresh(self, surface, *, context=None):
        def action():
            if surface not in ("health", "layout", "effect-list", "current"):
                raise AdapterError("bad-request")
            if self.config.listed_only:
                return self._result()  # inert; never load credentials or construct a transport
            self._start(context)
            self._check(context)
            if surface == "health":
                with self._lock:
                    if self.clock().mono - self._last_refresh < 5:
                        return self._result("not-sent", error="deadline-exceeded")
                    self._last_refresh = self.clock().mono
                    self._obs = replace(self._obs, checked_at=self.clock().wall)
                    needs_ack = self._ready and self._obs.direct_health != self.clock().mono
                if needs_ack:
                    self._subscribe(self._client)
                    expires = time.monotonic() + max(0, context.deadline - self.clock().mono)
                    while not self._suback.is_set():
                        self._check(context)
                        if time.monotonic() >= expires:
                            raise AdapterError("deadline-exceeded")
                        self._suback.wait(.01)
            with self._lock:
                if surface == "health":
                    healthy = self._ready and self._client.is_connected() and "offline" not in self._lamps.values()
                    if not healthy:
                        self._obs = replace(self._obs, direct_health=None)
                    self._event("read")
                elif surface == "layout" and self._obs.direct_paired:
                    geometry = dict(type="pendant", points=["up", "down"])
                    path = dict(rule="pendant-v2", coordinate_space="normalized-device", aspect=1,
                                points=[dict(id=p, x=.5, y=i, position=0, placed="device")
                                        for i, p in enumerate(("up", "down"))])
                    self._layout = LayoutCache(geometry, path, self.clock())
            return self._result()
        return self._run(context, action, passive=True)

    def pairing_start(self, *, context=None):
        def action():
            self._check(context)
            self._start(context)
            expires = time.monotonic() + max(0, context.deadline - self.clock().mono)
            while not self._ready and not self._validation_refused:
                if (self._tainted or self.clock().mono >= context.deadline
                        or time.monotonic() >= expires):
                    raise AdapterError("device-unreachable")
                self._check(context)
                self._suback.wait(.01)
            if not self._ready:
                raise AdapterError("not-paired")
            return self._result(pairing=PairingReply(200, True))
        return self._run(context, action)

    def play_effect(self, effect, settings, *, context=None):
        def action():
            self._allow()
            raise AdapterError("unsupported")
        return self._run(context, action, output=True)

    def _allow(self, *, owner_intent=False):
        truth = self.owner_intent_truth() if owner_intent else self.truth()
        if truth.state != "ready":
            word = truth.connection["blocked"] or "device-unreachable"
            if word == "device-unreachable" and not self._ready:
                word = "mqtt-disconnected"
            raise AdapterError(word)
        if self._drain is not None:
            raise AdapterError("ambiguous-command")
        if self._store is None or self._journal_failed:
            raise AdapterError("unsupported")
        if not self._socket_linger:
            raise AdapterError("unsupported")
        if len(self._clearance) >= 128:
            raise AdapterError("deadline-exceeded")

    def _valid_payloads(self, payloads):
        if (not isinstance(payloads, (list, tuple)) or len(payloads) != 2
                or all(value is None for value in payloads)):
            return False
        if all(value is None or
               (self._profile is None and isinstance(value, dict)
                    and set(value) == {"state"} and value["state"] == "OFF") or
               (isinstance(value, dict) and set(value) == {"color_temp", "transition"}
                    and type(value["color_temp"]) is int and value["color_temp"] == 427
                    and type(value["transition"]) is int and value["transition"] == 2)
               for value in payloads):
            return True
        if any(value is None for value in payloads):
            return False
        for value in payloads:
            if not isinstance(value, dict) or not _number(value.get("transition"), 0, 3600):
                return False
            if value.get("state") == "OFF" and set(value) == {"state", "transition"}:
                continue
            if value.get("state") != "ON" or type(value.get("brightness")) is not int or not 1 <= value["brightness"] <= 254:
                return False
            if set(value) == {"state", "brightness", "transition", "color_temp"}:
                if not _colour(dict(ct=value["color_temp"])):
                    return False
            elif set(value) == {"state", "brightness", "transition", "color"} and isinstance(value["color"], dict):
                if set(value["color"]) != {"hue", "saturation"} or not _colour(dict(
                        hue=value["color"]["hue"], sat=value["color"]["saturation"])):
                    return False
            else:
                return False
        return True

    def _uncertain(self, components, receipt, ordinal, context):
        with self._lock:
            self._tainted = True
            self._quarantine_now()
            epoch = self._quarantine.epoch
            self._records = (self._records + [DispatchRecord(ordinal, epoch, "uncertain", draining=True)])[-64:]
            self._drain = dict(receipt=receipt, ordinal=ordinal, epoch=epoch, until=context.deadline + 30)
        # QoS0 has no application reply to drain. Abort immediately to fence
        # unsent bytes; retain its receipt/accounting permit through D anyway.
        aborted = self._abort(context=context, wait=False)
        with self._lock:
            self._drain["aborted"] = aborted
        # The pre-send marker is already durable. Background tick persists
        # classification; never restart the expired caller's storage deadline.
        return self._result("uncertain", error="ambiguous-command", cancelled=True, components=tuple(components))

    def _dispatch(self, payloads, settings, context, *, animation, owner_intent=False):
        self._allow(owner_intent=owner_intent)
        if not self._valid_payloads(payloads):
            raise AdapterError("bad-request")
        targets = [(lamp, base, payload) for lamp, base, payload in
                   zip(("up", "down"), self._binding.topics, payloads) if payload is not None]
        count = len(targets)
        self._check(context)
        with self._lock:
            generation = self._operation_generation
            if not animation:
                self._disturbed += 1  # a look or correction, whoever asked for it
            last = self._last_animation if animation else self._last_look
            owned, old_brightness = self._owned, self._owned_brightness
        # One-second floor; looks can immediately follow animation. No backlog.
        wait_until = last + 1
        expires = time.monotonic() + max(0, context.deadline - self.clock().mono)
        while self.clock().mono < wait_until:
            self._check(context, generation)
            if time.monotonic() >= expires:
                raise AdapterError("deadline-exceeded")
            with self._lane:
                self._lane.wait(min(.02, wait_until - self.clock().mono))
        with self._lock:
            clearing = owner_intent and self._no_profile_recoverable(self.clock())
        if not clearing:
            with self._lock:
                self._ordinal += 1
                ordinal = self._ordinal
                self._pending[str(ordinal)] = dict(payloads=deepcopy(payloads), monitor=True)
            if not self._save(context):
                with self._lock:
                    self._pending.pop(str(ordinal), None)  # no Paho call followed the failed marker
                raise AdapterError(self._store_error or "internal")
        else:
            with self._journal_lock:
                with self._lock:
                    self._check(context, generation)
                    self._allow(owner_intent=True)
                    self._ordinal += 1
                    ordinal = self._ordinal
                    marker = dict(payloads=deepcopy(payloads), monitor=True)
                    # Retire the old journal and install ONLY the new intent's
                    # crash marker in one durable write before touching Paho.
                    value = self._journal()
                    value.update(pending={str(ordinal): marker}, quarantined=False, no_profile_hold=None)
                if not self._save(context, value=value):
                    raise AdapterError(self._store_error or "internal")
                with self._lock:
                    self._check(context, generation)
                    self._pending = {str(ordinal): marker}
                    self._quarantine = self._no_profile_hold = None
                    self._read_started, self._reports, self._report_times = None, {}, {}
        components = []
        for index, (lamp, base, payload) in enumerate(targets):
            receipt = None
            try:
                self._check(context, generation)
                self._allow()
            except AdapterError as error:
                return self._finish_partial(components, ordinal, error.word, context, count=count)
            try:
                command = dict(payload)
                if animation and owned and self._profile is not None:
                    # The reviewed profile permits colour-only continuations.
                    # Without it, preserve the inherited v2 full-state payload;
                    # the same generation checks still fence foreign changes.
                    command.pop("state", None)
                    if payload.get("brightness") == old_brightness:
                        command.pop("brightness", None)
                receipt = self._client.publish(base + "/set", json.dumps(command, separators=(",", ":")), qos=0, retain=False)
                # Threaded Paho 2.1.0/2.2.0 QoS 0: 0 means queued, 4 means no socket
                # and nothing enqueued. Queue-size (15) only applies to QoS>0.
                if receipt.rc == 4:
                    return self._finish_partial(components, ordinal, "mqtt-disconnected", context, count=count)
                if receipt.rc != 0:
                    return self._uncertain(components + ["uncertain"] + ["not-sent"] * (count - 1 - index), receipt, ordinal, context)
                while not receipt.is_published():
                    if self._profile is not None:
                        self._check(context, generation)
                    elif self.clock().mono >= context.deadline or self._closed:
                        raise AdapterError("deadline-exceeded")
                    # Once rc=0 queued the command, foreign cancellation cannot
                    # make its handoff uncertain. Finish this bounded receipt
                    # wait, then fence the next lamp; v2 correction repairs it.
                    if not self._ready or self._tainted or time.monotonic() >= expires:
                        raise AdapterError("deadline-exceeded")
                    with self._lane:
                        self._lane.wait(.01)
                components.append("accepted")
                with self._lock:
                    if payload.get("state") == "OFF" and self._profile:
                        self._own_off_until[lamp] = max(self._own_off_until[lamp],
                            self.clock().mono + payload["transition"] + self._profile.report_delay)
                    elif payload.get("state") == "OFF":
                        # No-profile reports have no reviewed provenance. Add
                        # one second of lag to the transition clamped to 1-2 s.
                        self._own_off_until[lamp] = max(self._own_off_until[lamp],
                            self.clock().mono + 1 + min(max(payload.get("transition", 0), 1), 2))
                    if animation:
                        self._last_animation = self.clock().mono
                    else:
                        self._last_look = self.clock().mono
                        if payload.get("state") == "ON":
                            self._last_warm = self.clock().mono
            except Exception:
                # is_published can raise too; no assumption that nothing left.
                return self._uncertain(components + ["uncertain"] + ["not-sent"] * (count - 1 - index), receipt, ordinal, context)
        with self._lock:
            self._pending.pop(str(ordinal), None)
            self._records = (self._records + [DispatchRecord(ordinal, 0, "accepted")])[-64:]
        saved = self._retire_handed(context)
        try:
            self._check(context, generation)
        except AdapterError:
            with self._lock:
                if self._profile is not None or generation == self._generation:
                    self._cancel()
            return self._result(error="deadline-exceeded", cancelled=True, components=tuple(components))
        if not saved:
            with self._lock:
                self._cancel()
            return self._result(error="deadline-exceeded" if self._store_error == "deadline-exceeded" else "internal",
                                cancelled=True, components=tuple(components))
        with self._lock:
            kind = targets[0][2].get("state")
            self._event("colour" if kind == "ON" else "off" if kind == "OFF" else "correction",
                        tuple(lamp for lamp, _, _ in targets))
            self._owned = animation
            self._owned_brightness = payloads[0].get("brightness") if animation else None
            self._current_intent = deepcopy(payloads)
            self._intent_at = self.clock().mono
            if settings is None:
                self._receipt = self._sent = None
                return self._result(components=tuple(components))
            samples = [dict(point=p, colour=(dict(ct=v["color_temp"]) if "color_temp" in v else
                       dict(hue=v["color"]["hue"], sat=v["color"]["saturation"])))
                       for p, v in zip(("up", "down"), payloads)]
            sent = dict(at=self.clock().wall, route="direct", **asdict(settings), effect=None, confirmation="handoff")
            frame = dict(sent=dict(sent, frame=revision(dict(sent=sent, samples=samples))), samples=samples)
            require_fits(frame)
            self._receipt = deepcopy(frame)
            self._sent = dict(up=deepcopy(samples[0]["colour"]), down=deepcopy(samples[1]["colour"]), **asdict(settings))
            return self._result(components=tuple(components), frame=deepcopy(frame))

    def _finish_partial(self, components, ordinal, word, context, *, count=2):
        with self._lock:
            self._pending.pop(str(ordinal), None)
            if components:
                if self._profile is not None or self._generation == self._operation_generation:
                    self._cancel()
                self._records = (self._records + [DispatchRecord(ordinal, 0, "known-partial")])[-64:]
        self._retire_handed(context)
        return self._result("known-partial" if components else "not-sent", error=word,
                            cancelled=bool(components), components=tuple(components + ["not-sent"] * (count - len(components))))

    def _retire_handed(self, context):
        # A foreign event can already have ended the controller generation.
        # Retiring known handoffs is bookkeeping only, so it survives that
        # cancellation under the ORIGINAL deadline. It cannot publish anything.
        if self._profile is None and self._generation != self._operation_generation:
            context = DispatchContext(context.deadline, lambda: True)
        return self._save(context)

    def apply_colours(self, frame, *, start=False, context=None):
        def action():
            self._allow(owner_intent=start is True)
            if (not isinstance(frame, ColourFrame) or not _number(frame.phase, 0, 1) or frame.phase == 1
                    or not isinstance(frame.samples, (tuple, list)) or len(frame.samples) != 2
                    or any(not isinstance(s, Sample) or not _colour(s.colour) for s in frame.samples)
                    or [s.point for s in frame.samples] != ["up", "down"]):
                raise AdapterError("bad-request")
            _settings(frame.settings)
            payloads = [dict(state="ON", brightness=max(1, round(frame.settings.brightness * 254 / 100)),
                             transition=.3, **_native(s.colour)) for s in frame.samples]
            return self._dispatch(payloads, frame.settings, context, animation=True, owner_intent=start is True)
        return self._run(context, action, output=True)

    def apply_step(self, settings, phase, *, programs=None, start=False, context=None):
        """Controller seam for inherited native-fade scheduling, evaluated once.

        The controller also uses farbspiel.step_delay/interval and its own still
        generation/receipt scheduling. This adapter does not invent a curve.
        """
        def action():
            self._allow(owner_intent=start is True)
            _settings(settings)
            if not _number(phase, 0, 1) or phase == 1:
                raise AdapterError("bad-request")
            from ..farbspiel import step_payloads
            payloads = step_payloads(asdict(settings), phase, programs)
            return self._dispatch([payloads[p] for p in ("up", "down")], settings, context,
                                  animation=True, owner_intent=start is True)
        return self._run(context, action, output=True)

    def set_power(self, on, *, colour=None, brightness=200, transition=2, stop=False, owner_intent=False, context=None):
        def action():
            self._allow(owner_intent=owner_intent is True)
            if (type(on) is not bool or type(stop) is not bool or type(brightness) is not int
                    or not 1 <= brightness <= 254 or not _number(transition, 0, 3600)
                    or colour is not None and not _colour(colour)):
                raise AdapterError("bad-request")
            payload = dict(state="ON" if on else "OFF", transition=transition)
            if on:
                payload.update(brightness=brightness, **_native(colour if colour is not None else dict(ct=370)))
            return self._dispatch([payload, payload], None, context, animation=False, owner_intent=owner_intent is True)
        return self._run(context, action, output=True, look=True, stop=stop is True)

    def correct_bare_on(self, lamp, *, context=None):
        """Controller's v2 ON correction after its debounce/summary fence.

        Accept one lamp name or a pair in one dispatch under the look floor.
        The controller coalesces v2 summaries and fences newer commands.
        """
        def action():
            self._allow()
            lamps = (lamp,) if isinstance(lamp, str) else lamp
            if (not isinstance(lamps, (tuple, list)) or not 1 <= len(lamps) <= 2
                    or any(p not in ("up", "down") for p in lamps)
                    or len(set(lamps)) != len(lamps)):
                raise AdapterError("bad-request")
            payloads = [dict(color_temp=427, transition=2) if p in lamps else None
                        for p in ("up", "down")]
            return self._dispatch(payloads, None, context, animation=False)
        return self._run(context, action, output=True, look=True)

    def correct_off(self, lamps, *, bare_on=(), context=None):
        """No-profile v2 correction: exactly one bare OFF per affected lamp.

        A mixed OFF/ON summary shares one dispatch, so both lamps retain the
        same debounce and look floor. Neither correction is owner intent.
        """
        def action():
            self._allow()
            if self._profile is not None:
                raise AdapterError("unsupported")
            off = (lamps,) if isinstance(lamps, str) else lamps
            if (not isinstance(off, (tuple, list)) or not isinstance(bare_on, (tuple, list))
                    or not off or len(off) + len(bare_on) > 2
                    or any(p not in ("up", "down") for p in (*off, *bare_on))
                    or len(set((*off, *bare_on))) != len(off) + len(bare_on)):
                raise AdapterError("bad-request")
            payloads = [dict(state="OFF") if p in off else
                        dict(color_temp=427, transition=2) if p in bare_on else None
                        for p in ("up", "down")]
            return self._dispatch(payloads, None, context, animation=False)
        return self._run(context, action, output=True, look=True)

    def tick(self, *, context=None):
        """Bounded background drain/close work; never resumes or repeats output."""
        def action():
            if self.config.listed_only:
                return self._result()
            with self._lock:
                drain = self._drain
            if not drain:
                self._start(context)
            if drain:
                late = False
                try:
                    late = drain["receipt"] is not None and drain["receipt"].is_published()
                except Exception:
                    pass
                if late or self.clock().mono >= drain["until"]:
                    if not drain.get("aborted") and not self._abort(context=context):
                        return self._result("not-sent", error="ambiguous-command")
                    with self._lock:
                        self._records = [replace(r, outcome="accepted" if late else r.outcome,
                                                 draining=False, late_reply=late)
                                         if r.ordinal == drain["ordinal"] else r for r in self._records]
                        self._drain = None
                        self._recover_after = self.clock().mono + self._window()
            elif self._tainted:
                if not self._abort(context=context):
                    return self._result("not-sent", error="ambiguous-command")
            with self._lock:
                self._clearance = [c for c in self._clearance
                                   if self.clock().mono <= self._monitor_until.get(c["epoch"], -1)]
                if self._suspicion_mono is not None and self.clock().mono - self._suspicion_mono >= 86400:
                    self._k, self._last_suspicion = 0, None
                    self._suspicion_mono = None
            self._save(context)
            return self._result()
        return self._run(context, action, passive=True)

    def reconcile(self, *, epoch, context=None):
        def action():
            if self.config.listed_only:
                raise AdapterError("listed-only")
            self._load(context)
            with self._lock:
                if type(epoch) is not int or self._quarantine is None or epoch != self._quarantine.epoch:
                    raise AdapterError("deadline-exceeded")
                if (self._journal_failed or self._profile is None or self._drain is not None
                        or self.clock().mono < self._recover_after):
                    raise AdapterError("ambiguous-command")
            self._start(context)
            if not self._ready:
                raise AdapterError("mqtt-disconnected")
            if self._read_started is None:
                with self._lock:
                    self._read_started, self._reports = self.clock().mono, {}
                    self._report_times = {}
                for base in self._binding.topics:
                    try:
                        self._check(context)
                        expires = time.monotonic() + max(0, context.deadline - self.clock().mono)
                        receipt = self._client.publish(base + "/get", '{"state":"","brightness":"","color":"","color_temp":""}',
                                                       qos=0, retain=False)
                        if receipt.rc != 0:
                            raise AdapterError("device-unreachable")
                        while not receipt.is_published():
                            self._check(context)
                            if not self._ready or self._tainted or time.monotonic() >= expires:
                                raise AdapterError("device-unreachable")
                            with self._lane:
                                self._lane.wait(.01)
                        self._check(context)
                    except Exception as error:
                        with self._lock:
                            self._read_started, self._reports, self._report_times = None, {}, {}
                        if isinstance(error, AdapterError):
                            raise
                        raise AdapterError("device-unreachable") from None
                return self._result()
            with self._lock:
                self._check(context)
                if self._quarantine.epoch != epoch:
                    raise AdapterError("deadline-exceeded")
                if self.clock().mono - self._read_started > 30:
                    self._read_started, self._reports, self._report_times = None, {}, {}
                    raise AdapterError("device-unreachable")
                if set(self._reports) != {"up", "down"} or "offline" in self._lamps.values():
                    if self.clock().mono - self._read_started > 30:
                        self._read_started, self._reports = None, {}
                    raise AdapterError("device-unreachable")
                actual = deepcopy(self._reports)
                if not self._pending:
                    raise AdapterError("ambiguous-command")
                clearances = [dict(until=self.clock().wall + 600, epoch=epoch, commands=deepcopy(p["payloads"]),
                                   baseline=actual, consumed=False) for p in self._pending.values() if p["monitor"]]
                if len(self._clearance) + len(clearances) > 128:
                    raise AdapterError("deadline-exceeded")
            # Stage retirement durably before atomic in-memory clearance. A
            # racing newer epoch must never be cleared by this old observation.
            with self._journal_lock:
                with self._lock:
                    if self._quarantine is None or self._quarantine.epoch != epoch:
                        raise AdapterError("deadline-exceeded")
                    value = self._journal()
                    value.update(pending={}, quarantined=False)
                    value["clearance"] = value["clearance"] + clearances
                try:
                    saved = self._store_call("save", value, context=context) is True
                except Exception:
                    saved = False
                with self._lock:
                    self._check(context)
                    if not saved or self._quarantine is None or self._quarantine.epoch != epoch:
                        raise AdapterError("ambiguous-command")
                    self._pending = {}
                    self._quarantine = None
                    self._clearance.extend(clearances)
                    self._monitor_until[epoch] = self.clock().mono + 600
                    self._reconciliation = ReconciliationSnapshot(epoch, self.clock(), self._ordinal, actual,
                                                                   False, True, True, True, True)
                    self._receipt = self._sent = None
                    self._records = [replace(r, cleared_by_relaxation=True) for r in self._records]
                    self._read_started, self._reports = None, {}
            return self._result()
        return self._run(context, action, passive=True)

    def close(self):
        """Runtime shutdown fences work and retires the client; sends no look."""
        with self._lock:
            graceful = not (self._tainted or self._drain or self._pending or self._busy)
            self._closed = True
            self._cancel()
            self._obs = replace(self._obs, closing=True)
        self._abort(graceful=graceful)


def build_runtime_adapter(row, *, clock=None, on_foreign=None):
    """Inert optional-module seam over RuntimeLight's private reviewed row.

    options: pendant_topics (two base topics), pendant_recovery_file (private
    preprovisioned journal), pendant_recovery_profile (Z2MRecoveryProfile fields).
    Runtime clock and foreign callback are required keyword arguments. Admission
    also requires scheduled tick(context=...) with its result inspected, plus
    registered close(). Construction refuses missing wiring before any I/O.
    """
    try:
        if not callable(clock) or not callable(on_foreign):
            raise AdapterError("bad-request")
        config, options = row.public.adapter, row.options
        endpoint = row.endpoint
        binding = PendantBinding(tuple(row.public.devices), tuple(options["pendant_topics"]),
                                 Path(row.credential.path), endpoint.address if endpoint else "127.0.0.1",
                                 endpoint.port if endpoint else 1883)
        profile = options.get("pendant_recovery_profile")
        return PendantAdapter(config, binding, clock=clock,
                              recovery_store=PendantRecoveryFile(options["pendant_recovery_file"]),
                              recovery_profile=Z2MRecoveryProfile(**profile) if profile is not None else None,
                              on_foreign=on_foreign)
    except Exception:
        raise AdapterError("bad-request") from None
