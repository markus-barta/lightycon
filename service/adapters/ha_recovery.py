"""Crash-safe private HA dispatch journal and typed device evidence.

No persisted monotonic timestamps are read. Startup bounds old socket closure
under the single-instance assumption; full S plus qualifying evidence follows.
"""

from copy import deepcopy
from dataclasses import dataclass
import json
import math
import os
import stat
import tempfile
import threading

from .base import AdapterError, Moment, check_private_json_depth


def empty_journal():
    return dict(schema=2, binding=None, epoch=0, pending={}, cleared=None, quarantined=False,
                backoff=dict(k=0, last_suspicion_wall=None, normal_window=0, active=False), incidents=[])


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _backoff(value):
    return (isinstance(value, dict) and set(value) == {
        "k", "last_suspicion_wall", "normal_window", "active"}
        and type(value["k"]) is int and 0 <= value["k"] <= 2**63 - 1
        and (value["last_suspicion_wall"] is None or _finite(value["last_suspicion_wall"]))
        and (value["k"] == 0 or value["last_suspicion_wall"] is not None)
        and _finite(value["normal_window"]) and type(value["active"]) is bool
        and (not value["active"] or value["normal_window"] > 0))


def _command(value):
    return (isinstance(value, dict) and set(value) == {"service", "body", "outcome"}
            and value["service"] in ("turn_on", "turn_off") and value["outcome"] == "uncertain"
            and isinstance(value["body"], dict) and isinstance(value["body"].get("entity_id"), list)
            and 1 <= len(value["body"]["entity_id"]) <= 4
            and all(isinstance(e, str) for e in value["body"]["entity_id"]))


def _clearance(value, epoch):
    if value is None:
        return True
    return (isinstance(value, dict) and set(value) == {
        "mode", "epoch", "profile", "commands", "baseline", "diagnostic_until_wall"}
        and value["mode"] in ("proof", "cleared by relaxation")
        and type(value["epoch"]) is int and 0 <= value["epoch"] <= epoch
        and isinstance(value["profile"], str) and isinstance(value["commands"], list)
        and len(value["commands"]) <= 128 and all(_command(c) for c in value["commands"])
        and isinstance(value["baseline"], dict) and 1 <= len(value["baseline"]) <= 4
        and all(isinstance(s, dict) and s.get("state") in ("on", "off")
                and isinstance(s.get("attributes"), dict) for s in value["baseline"].values())
        and type(value["diagnostic_until_wall"]) in (int, float)
        and math.isfinite(value["diagnostic_until_wall"]))


class HARecoveryFile:
    """One operator-provisioned file per logical output, outside the repository.

    create=True is a commissioning action, never an automatic startup repair.
    A missing, corrupt or incompatible existing record fails closed. Private
    commands live here; neither a path nor contents belongs in public answers.
    """
    def __init__(self, path, *, create=False):
        self._path = os.fspath(path)
        if create:
            fd = os.open(self._path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(json.dumps(empty_journal()).encode())
                stream.flush()
                os.fsync(stream.fileno())
            self._sync_directory()

    def _sync_directory(self):
        fd = os.open(os.path.dirname(self._path), os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def load(self):
        fd = os.open(self._path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 131072):
                raise ValueError()
            def pairs(items):
                value = {}
                for key, item in items:
                    if key in value:
                        raise ValueError()
                    value[key] = item
                return value
            raw = stream.read(131073)
            check_private_json_depth(raw)
            value = json.loads(raw, object_pairs_hook=pairs,
                parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
            return value

    def save(self, value):
        # Refuse unsafe replacement targets and directories before temp creation.
        self.load()
        directory = os.path.dirname(self._path)
        info = os.stat(directory, follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError()
        fd, temporary = tempfile.mkstemp(prefix=".ha-recovery-", dir=directory)
        # A failed temp remains private evidence, never automatic deletion.
        with os.fdopen(fd, "wb") as stream:
            raw = json.dumps(value, separators=(",", ":"), allow_nan=False).encode()
            if len(raw) > 131072:
                raise ValueError()
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self._path)
        self._sync_directory()


class HARecoveryJournal:
    def __init__(self, store, binding, *, window_for=None):
        self._store, self._binding = store, binding
        self._lock = threading.RLock()
        self.failed = False
        try:
            value = store.load()
            migrated = isinstance(value, dict) and value.get("schema") == 1
            if migrated:
                if (type(value["schema"]) is not int
                        or set(value) != {"schema", "binding", "epoch", "pending", "disabled", "cleared", "quarantined"}
                        or type(value["disabled"]) is not bool):
                    raise ValueError()
                value = deepcopy(value)
                # Validate before migration can consume a legacy diagnostic set.
                if (not isinstance(value["pending"], dict)
                        or not all(_command(c) for c in value["pending"].values())
                        or not _clearance(value["cleared"], value["epoch"])):
                    raise ValueError()
                disabled = value.pop("disabled")
                value.update(schema=2, backoff=empty_journal()["backoff"], incidents=[])
                if disabled:
                    commands = list(value["pending"].values()) or (value["cleared"] or {}).get("commands", [])
                    if not commands or window_for is None:
                        raise ValueError()
                    normal = window_for(max(c["body"].get("transition", 0) for c in commands))
                    value["backoff"].update(k=1, last_suspicion_wall=0, normal_window=normal, active=True)
                    value["quarantined"] = True
                    # V1 did not record which cleared command triggered the
                    # incident. Consume that diagnostic set rather than count
                    # the same pre-migration transition again.
                    if value["cleared"]:
                        value["cleared"]["commands"] = []
            if (not isinstance(value, dict) or set(value) != set(empty_journal())
                    or type(value["schema"]) is not int or value["schema"] != 2
                    or type(value["epoch"]) is not int or value["epoch"] < 0
                    or not isinstance(value["pending"], dict) or len(value["pending"]) > 256
                    or not all(isinstance(k, str) and _command(v) for k, v in value["pending"].items())
                    or not _backoff(value["backoff"])
                    or not isinstance(value["incidents"], list) or len(value["incidents"]) > 32
                    or any(not isinstance(i, dict) or set(i) != {"code", "light", "k", "epoch", "at"}
                           or i["code"] != "suspected-late-write" or not isinstance(i["light"], str)
                           or len(i["light"]) > 24 or type(i["k"]) is not int or i["k"] < 1
                           or type(i["epoch"]) is not int or not 1 <= i["epoch"] <= value["epoch"]
                           or not _finite(i["at"]) for i in value["incidents"])
                    or type(value["quarantined"]) is not bool
                    or value["quarantined"] and value["epoch"] < 1
                    or not _clearance(value["cleared"], value["epoch"])
                    or value["binding"] not in (None, binding)):
                raise ValueError()
            self.value = deepcopy(value)
            self.value["binding"] = binding
        except Exception:
            reject = getattr(store, "reject", None)
            if callable(reject):
                reject()
            self.value = empty_journal()
            self.failed = True
        else:
            if migrated:
                try:
                    store.save(self.value)  # Atomic, durable migration; failure stays closed.
                except Exception:
                    # The content was admitted. A failed write must not freeze
                    # it or describe it as unreadable recovery evidence.
                    note = getattr(store, "note_failure", None)
                    if callable(note):
                        note("recovery-write-failed")
                    self.value = empty_journal()
                    self.failed = True

    def change(self, update):
        with self._lock:
            if self.failed:
                raise AdapterError("device-unreachable")
            value = deepcopy(self.value)
            update(value)
            try:
                self._store.save(value)
            except Exception:
                self.failed = True
                raise AdapterError("device-unreachable") from None
            self.value = value

    def mark(self, identifier, service, body):
        def update(value):
            if len(value["pending"]) >= 128:
                raise AdapterError("size-limit")
            value["pending"][identifier] = dict(service=service, body=deepcopy(body), outcome="uncertain")
        self.change(update)

    def retire(self, identifier):
        self.change(lambda value: value["pending"].pop(identifier, None))

    def quarantine(self):
        self.change(lambda value: value.update(epoch=value["epoch"] + 1, quarantined=True))
        return self.value["epoch"]


@dataclass(frozen=True, repr=False)
class HADeviceEvidence:
    """Private full evidence from an integration-specific read-only observer.

    The provider must start an actual complete device observation after `after`.
    The shipped profile observer uses the named A7 availability assumptions,
    direct Hue bridge reads or HA-clock anchoring and source classification;
    none proves ordering. A GET,
    timestamp, context or absent assumed_state alone cannot mint evidence.
    Provider authority is private configuration, never a reader-controlled flag.
    """
    epoch: int
    binding: str
    profile_version: str
    started: Moment
    finished: Moment
    states: dict
    origin: str = "device"
    optimistic: bool = False
    restored: bool = False
    cached: bool = False
