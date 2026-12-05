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

from .base import AdapterError, Moment


def empty_journal():
    return dict(schema=1, binding=None, epoch=0, pending={}, disabled=False, cleared=None, quarantined=False)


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
            value = json.loads(stream.read(131073), object_pairs_hook=pairs,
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
    def __init__(self, store, binding):
        self._store, self._binding = store, binding
        self._lock = threading.RLock()
        self.failed = False
        try:
            value = store.load()
            if (not isinstance(value, dict) or set(value) != set(empty_journal())
                    or type(value["schema"]) is not int or value["schema"] != 1
                    or type(value["epoch"]) is not int or value["epoch"] < 0
                    or not isinstance(value["pending"], dict) or len(value["pending"]) > 256
                    or not all(isinstance(k, str) and _command(v) for k, v in value["pending"].items())
                    or type(value["disabled"]) is not bool
                    or type(value["quarantined"]) is not bool
                    or not _clearance(value["cleared"], value["epoch"])
                    or value["binding"] not in (None, binding)):
                raise ValueError()
            self.value = deepcopy(value)
            self.value["binding"] = binding
        except Exception:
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
