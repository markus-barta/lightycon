"""Durable, device-free storage-v3 library and the existing layout protocol.

Construct one Library(SnapshotStore(trusted_state_directory), factory_catalogue)
per controller. The factory is a v3 catalogue list or timestamp -> list callback.
Construction loads atomically and never saves. ``runtime()`` supplies detached
settings/end/preferences for the host to install IDLE, only for configured IDs.

Optional lock/capture/project/apply callbacks provide the controller boundary:
capture() -> {LightId: {settings, last_end, running, sent}}, project(view, effects)
-> complete response, apply(effects) -> bounded, non-raising state changes. They
run under lock; commit/save_background/repair must be called WITHOUT that lock.
Callbacks must never do I/O. One writer covers every replacement, including
repair. Runtime changes are recaptured before publication and cannot be revived.
The host processes due timers under that lock before returning a capture.

APIv3 binds these callbacks at construction and passes its complete private
runtime/effect plan to transact(). Background maintenance uses the same writer.
No running flags, frames, house runs or adapter recovery journals are persisted.
"""

from copy import deepcopy
import hashlib
import json
import os
import re
import secrets
import stat
import threading
import time

from . import library as v2
from .api_v3 import (MAX_REVISION, TIME_MAX, RECIPE_KEYS, favourites_valid,
                     identifier, integer, number, own_id, recipe_valid, scene_valid)
from .adapters.base import AdapterError, EffectRef, check_private_json_depth, public_times
from .layout_overlay import ControllerLayouts


MAX_BYTES = 2 * 1024 * 1024
MAX_REBASE_WRITES = 3
STORAGE_KEYS = v2.STORAGE_KEYS | {"light_states", "scene_targets", "layout_overlays"}
CONNECTION_KEYS = {"mode", "fallback", "house_enabled"}
LIGHT_KEYS = CONNECTION_KEYS | {"settings", "last_end", "favourites", "chosen"}
ENTRY_KEYS = v2.ENTRY_KEYS - {"targets"}
INVALID_STATE = ("lightycon: saved state invalid; using safe defaults "
                 "stage=state field=settings.json check=import")
PERSISTENCE_FAILURE = "lightycon: state persistence failed"
PERSISTENCE_RECOVERED = "lightycon: state persistence recovered"
V2_ROLLFORWARD = "lightycon: v2 roll-forward backup preserved"


def _encoded(value):
    data = json.dumps(value, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")
    if len(data) > MAX_BYTES:
        raise AdapterError("size-limit")
    return data


def _decoded(data):
    check_private_json_depth(data)
    return json.loads(data.decode("utf-8"), object_pairs_hook=v2._json_object,
                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))


class SnapshotFailure(Exception):
    """Fixed private failure; replaced conservatively includes attempted replace."""
    def __init__(self, replaced=False):
        super().__init__("state persistence failed")
        self.replaced = replaced


class SnapshotStore:
    """Only configured paths, bounded private regular files, one shared writer.

    checkpoint(name) is an optional fault-injection seam; it sees no state/path.
    The directory may be a trusted StateDirectory symlink, resolved once. Snapshot
    and backup names are fixed; all file opens are descriptor-relative NOFOLLOW.
    """
    def __init__(self, state_dir, *, checkpoint=lambda _: None):
        self.state_dir = os.path.realpath(state_dir)
        self.writer = threading.Lock()
        self.checkpoint = checkpoint
        self.legacy = {}
        self.log = lambda _: None

    def _directory(self):
        return os.open(self.state_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)

    @staticmethod
    def _private(info):
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise ValueError()

    def _read_file(self, directory, name, *, sync=False):
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            self._private(os.fstat(fd))
            with os.fdopen(fd, "rb", closefd=False) as stream:
                data = stream.read(MAX_BYTES + 1)
                if sync:
                    os.fsync(stream.fileno())
        finally:
            os.close(fd)
        if len(data) > MAX_BYTES:
            raise ValueError()
        return data

    def read(self):
        directory = self._directory()
        try:
            try:
                raw = self._read_file(directory, "settings.json")
            except FileNotFoundError:
                return None, None  # only an absent snapshot in an existing directory is fresh
            return _decoded(raw), raw
        finally:
            os.close(directory)

    def cleanup(self):
        """Startup only: remove this writer's owned regular crash temporaries."""
        directory = self._directory()
        try:
            for name in os.listdir(directory):
                if not re.fullmatch(r"\.settings-(?:v3-)?(?:backup-)?[0-9a-f]{32}", name):
                    continue
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                        and stat.S_IMODE(info.st_mode) == 0o600):
                    os.unlink(name, dir_fd=directory)
        finally:
            os.close(directory)

    def _destination(self, directory):
        try:
            self._private(os.stat("settings.json", dir_fd=directory, follow_symlinks=False))
        except FileNotFoundError:
            pass

    def _temporary(self, directory, data, prefix, fence):
        name = prefix + secrets.token_hex(16)
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(data)
                stream.flush()
                fence()
                self.checkpoint("before-file-fsync")
                os.fsync(stream.fileno())
                self.checkpoint("after-file-fsync")
                fence()
            return name
        except BaseException:
            os.unlink(name, dir_fd=directory)
            raise

    def _backups(self, directory, fence):
        for version, raw in list(self.legacy.items()):
            name = "settings-v%d.json" % version
            rollforward = False
            try:
                existing = self._read_file(directory, name, sync=True)
            except FileNotFoundError:
                existing = None
            if existing is not None and existing != raw and version == 2:
                # v2 can have saved newer bytes during an intentional rollback.
                # Keep the original backup and preserve this exact input too.
                name = "settings-v2." + hashlib.sha256(raw).hexdigest() + ".json"
                rollforward = True
                try:
                    existing = self._read_file(directory, name, sync=True)
                except FileNotFoundError:
                    existing = None
            if existing is not None:
                if existing != raw:
                    # Preserve both pieces of evidence; never replace a backup.
                    raise ValueError()
            else:
                temporary = self._temporary(directory, raw, ".settings-v3-backup-", fence)
                try:
                    fence()
                    self.checkpoint("before-backup-link")
                    os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory,
                            follow_symlinks=False)
                    self.checkpoint("after-backup-link")
                finally:
                    os.unlink(temporary, dir_fd=directory)
            self.checkpoint("before-backup-directory-fsync")
            os.fsync(directory)
            self.checkpoint("after-backup-directory-fsync")
            fence()
            del self.legacy[version]
            if rollforward:
                self.log(V2_ROLLFORWARD)

    def write(self, snapshot, *, fence=lambda: None):
        """Caller owns writer. A failed/late write may have replaced disk bytes."""
        directory, temporary, replaced = None, None, False
        try:
            data = _encoded(snapshot)
            fence()
            directory = self._directory()
            self._destination(directory)
            self._backups(directory, fence)
            temporary = self._temporary(directory, data, ".settings-v3-", fence)
            self._destination(directory)
            fence()
            self.checkpoint("before-replace")
            fence()
            replaced = True  # also covers an injected exception after replace
            os.replace(temporary, "settings.json", src_dir_fd=directory, dst_dir_fd=directory)
            temporary = None
            self.checkpoint("after-replace")
            fence()
            self.checkpoint("before-directory-fsync")
            os.fsync(directory)
            self.checkpoint("after-directory-fsync")
            fence()
        except Exception:
            raise SnapshotFailure(replaced) from None
        finally:
            if directory is not None:
                if temporary is not None:
                    try:
                        os.unlink(temporary, dir_fd=directory)
                    except FileNotFoundError:
                        pass
                os.close(directory)


class _ImportStore:
    """Feed already bounded, private bytes through the actual v2 load path."""
    def __init__(self, value, raw):
        self.writer = threading.Lock()
        self.value, self.raw, self.legacy_bytes = value, raw, None

    def cleanup(self):
        pass

    def read(self):
        return deepcopy(self.value), self.raw


class _Fence:
    def __init__(self, deadline, clock):
        self.clock, self.deadline = clock, deadline
        self.expires = time.monotonic() + max(0, deadline - clock().mono)
        self.guard = threading.Lock()
        self.done = threading.Event()
        self.rejected, self.error = False, None

    def remaining(self):
        return max(0, min(self.deadline - self.clock().mono, self.expires - time.monotonic()))

    def check(self):
        if self.rejected or self.remaining() <= 0:
            raise AdapterError("persistence-failed")


class Library:
    """Committed library view, durable transactions, and same-writer maintenance.

    configs is an iterable of trusted AdapterConfig values, not API input.
    Removed IDs remain on disk but runtime() returns only configured lights.
    Callers own the operation ledger; this class never rolls it back or retries
    a rejected mutation. Untrusted/corrupt startup state blocks all future saves.
    """
    def __init__(self, store, factory, *, configs=(), lock=None, capture=None,
                 project=None, apply=None, clock=time.time, log=lambda _: None,
                 monotonic=time.monotonic):
        self.store = store
        self.factory = factory if callable(factory) else lambda _: deepcopy(factory)
        self.clock, self.log = clock, log
        self.monotonic = monotonic
        self.retry_at, self.retry_delay = 0., 1.
        self.failure_streak = False
        self.store.log = log
        self.lock = lock if lock is not None else threading.RLock()
        self.capture, self.project, self.apply = capture, project, apply
        self.saved = None
        self.maintenance_enabled = True
        self.configs = {config.light: config for config in configs}
        self.serial = threading.Lock()
        self.pending, self.repair_pending, self.invalid = False, False, False
        self._active = None
        self._factory = deepcopy(self.factory(self.clock()))
        if (len(self._factory) != 31 or not v2.valid_catalogue(
                [dict(p, targets=deepcopy(v2.TARGETS)) for p in self._factory])
                or any(p.keys() != ENTRY_KEYS or p["edited"] or own_id(p["id"]) for p in self._factory)
                or "rainbow" not in {p["id"] for p in self._factory}):
            raise ValueError("invalid factory catalogue")
        self.factory_ids = tuple(p["id"] for p in self._factory)
        self.state = self._defaults()
        self._load()

    def _persistence_result(self, success):
        """Writer and state lock held; only maintenance obeys the retry time."""
        if success:
            if self.failure_streak:
                self.log(PERSISTENCE_RECOVERED)
            self.retry_at, self.retry_delay = 0., 1.
            self.failure_streak = False
        else:
            if not self.failure_streak:
                self.log(PERSISTENCE_FAILURE)
            self.failure_streak = True
            self.retry_at = self.monotonic() + self.retry_delay
            self.retry_delay = min(60., self.retry_delay * 2)

    def bind(self, *, lock, capture, saved):
        """Install the idle controller boundary before serving any requests."""
        self.lock, self.capture, self.saved = lock, capture, saved

    def transact(self, candidate, *, expect, deadline, clock, transaction):
        return self.commit(candidate, expect=expect, deadline=deadline, clock=clock, transaction=transaction)

    def _prepare(self, staged, transaction, *, at=None):
        if transaction is None:
            snapshot, effects = self._rebase(staged, self._capture(), at=at)
            return snapshot, effects
        proposed = self._view(staged)
        proposed["library_pending"] = False
        plan = transaction.prepare(proposed)
        snapshot, _ = self._rebase(staged, transaction.runtime(plan), at=at)
        return snapshot, plan

    def _default_light(self, lid):
        config = self.configs.get(lid)
        prefs = dict(mode="direct" if config is None else config.mode,
                     fallback=False, house_enabled=bool(config and config.house_enabled))
        if lid != "pendant":
            prefs.update(settings=dict(v2.DEFAULT_SETTINGS, light=lid), last_end=None,
                         favourites=v2.default_favourites(), chosen="4")
        return prefs

    def _defaults(self):
        return dict(storage_version=3, library_revision=0, settings=deepcopy(v2.DEFAULT_SETTINGS),
                    last_end=None, scenes=[], builtin_overrides={}, hidden_builtins=[],
                    favourites=v2.default_favourites(), chosen="4", light_states={},
                    scene_targets={sid: deepcopy(v2.TARGETS) for sid in self.factory_ids}, layout_overlays={})

    def _baseline(self):
        result = deepcopy(self.factory(self.clock()))
        if (tuple(p["id"] for p in result) != self.factory_ids
                or not v2.valid_catalogue([dict(p, targets=deepcopy(v2.TARGETS)) for p in result])):
            raise ValueError("invalid factory catalogue")
        return result

    def _view(self, state):
        visible, hidden = [], []
        for base in self._baseline():
            scene = state["builtin_overrides"].get(base["id"])
            if scene is not None:
                base.update(names={key: scene["name"] for key in ("en", "de")},
                            **{key: deepcopy(scene[key]) for key in RECIPE_KEYS})
            base["edited"] = scene is not None or state["scene_targets"][base["id"]] != v2.TARGETS
            (hidden if base["id"] in state["hidden_builtins"] else visible).append(base)
        visible.extend(deepcopy(state["scenes"]))
        lights = deepcopy(state["light_states"])
        for lid in self.configs:
            lights.setdefault(lid, self._default_light(lid))
        lights.setdefault("pendant", self._default_light("pendant"))
        lights["pendant"].update(favourites=deepcopy(state["favourites"]), chosen=state["chosen"])
        # Keep stored preferences in candidates. runtime() and API status mask
        # listed-only policy without persisting that effective false value.
        return dict(programs=visible, hidden_programs=hidden,
                    library_revision=state["library_revision"], library_pending=self.pending,
                    builtin_overrides=deepcopy(state["builtin_overrides"]), light_states=lights,
                    scene_targets=deepcopy(state["scene_targets"]), layout_overlays=deepcopy(state["layout_overlays"]))

    def view(self):
        with self.lock:
            return self._view(self.state)

    def runtime(self):
        """Restore only configured state; caller installs it idle with no sends."""
        with self.lock:
            result = {}
            for lid in self.configs:
                value = deepcopy(self.state["light_states"].get(lid, self._default_light(lid)))
                if lid == "pendant":
                    value.update({key: deepcopy(self.state[key]) for key in ("settings", "last_end", "favourites", "chosen")})
                if self.configs[lid].listed_only:
                    value["house_enabled"] = False
                result[lid] = value
            return result

    @staticmethod
    def _last(value):
        # Inherited timestamps are finite Unix seconds, not recipe/geometry
        # numbers. Preserve their precision; wire projection rounds separately.
        return (value is None or v2.valid_last_end(value) and 0 <= value["at"] <= TIME_MAX)

    def _validate(self, state):
        if (not isinstance(state, dict) or state.keys() != STORAGE_KEYS
                or type(state["storage_version"]) is not int or state["storage_version"] != 3
                or not integer(state["library_revision"], 0, MAX_REVISION)
                or not isinstance(state["scenes"], list) or len(state["scenes"]) > 32
                or not isinstance(state["builtin_overrides"], dict)
                or any(sid not in self.factory_ids or not scene_valid(scene)
                       for sid, scene in state["builtin_overrides"].items())
                or not isinstance(state["hidden_builtins"], list)
                or state["hidden_builtins"] != [sid for sid in self.factory_ids if sid in state["hidden_builtins"]]
                or not favourites_valid(state["favourites"]) or state["chosen"] not in v2.SLOTS):
            raise ValueError()
        known = set(self.factory_ids)
        for scene in state["scenes"]:
            if (not isinstance(scene, dict) or scene.keys() != ENTRY_KEYS or not own_id(scene["id"])
                    or scene["id"] in known or not v2.valid_entry(dict(scene, targets=deepcopy(v2.TARGETS)))):
                raise ValueError()
            known.add(scene["id"])
        if not v2.valid_settings(state["settings"], known) or not self._last(state["last_end"]):
            raise ValueError()
        if not isinstance(state["light_states"], dict):
            raise ValueError()
        for lid, prefs in state["light_states"].items():
            if (not identifier(lid) or not isinstance(prefs, dict)
                    or prefs.keys() != (CONNECTION_KEYS if lid == "pendant" else LIGHT_KEYS)
                    or prefs["mode"] not in ("direct", "home-assistant")
                    or any(type(prefs[k]) is not bool for k in ("fallback", "house_enabled"))):
                raise ValueError()
            if lid != "pendant":
                settings = prefs["settings"]
                if (not isinstance(settings, dict) or settings.get("light") != lid
                        or not v2.valid_settings(dict(settings, light="pendant"), known)
                        or not self._last(prefs["last_end"]) or not favourites_valid(prefs["favourites"])
                        or prefs["chosen"] not in v2.SLOTS):
                    raise ValueError()
        maps = state["scene_targets"]
        if not isinstance(maps, dict) or maps.keys() != known:
            raise ValueError()
        for sid, targets in maps.items():
            if (not isinstance(targets, dict) or not 1 <= len(targets) <= 16
                    or targets.get("pendant") != v2.TARGETS["pendant"]
                    or any(not identifier(lid) or not self._target(target) for lid, target in targets.items())):
                raise ValueError()
            replacement = dict(contract_version=3, expect=MAX_REVISION, id=sid, targets=targets)
            if len(_encoded(replacement)) > 16384:
                raise AdapterError("size-limit")
        overlays = state["layout_overlays"]
        if not isinstance(overlays, dict):
            raise ValueError()
        for lid, overlay in overlays.items():
            if (not identifier(lid) or lid == "pendant" or not isinstance(overlay, dict)
                    or overlay.keys() != {"base_geometry", "points"}
                    or not isinstance(overlay["base_geometry"], str)
                    or not re.fullmatch(r"[0-9a-f]{64}", overlay["base_geometry"])
                    or lid in self.configs and self.configs[lid].adapter != "hue"
                    or not isinstance(overlay["points"], list) or len(overlay["points"]) > 256):
                raise ValueError()
            seen = set()
            for point in overlay["points"]:
                if (not isinstance(point, dict) or point.keys() != {"point", "x", "y"}
                        or not isinstance(point["point"], str)
                        or not re.fullmatch(r"channel:(?:0|[1-9][0-9]{0,2})", point["point"])
                        or int(point["point"][8:]) > 255 or point["point"] in seen
                        or not number(point["x"], 0, 1) or not number(point["y"], 0, 1)):
                    raise ValueError()
                seen.add(point["point"])
        _encoded(state)

    @staticmethod
    def _target(target):
        if not isinstance(target, dict):
            return False
        if target == {"source": "self"}:
            return True
        if target.keys() == RECIPE_KEYS | {"source"} and target["source"] == "colours":
            return recipe_valid({k: target[k] for k in RECIPE_KEYS})
        if target.keys() == {"source", "effect"} and target["source"] == "effect":
            try:
                EffectRef(target["effect"], "Reference")
                return True
            except AdapterError:
                return False
        return False

    def _load(self):
        try:
            self.store.cleanup()
        except FileNotFoundError:
            pass
        except Exception:
            self.log("lightycon: temporary state cleanup failed")
        try:
            value, raw = self.store.read()
        except Exception:
            self.invalid = True
            self.log(INVALID_STATE)
            return
        if raw is None:
            return
        try:
            version = value.get("storage_version") if isinstance(value, dict) else None
            if version == 3 and type(version) is int:
                self._validate(value)
                self.state = deepcopy(value)
                return
            if not isinstance(value, dict) or "storage_version" in value and (type(version) is not int or version != 2):
                raise ValueError()
            if len(raw) > v2.MAX_BYTES:
                raise ValueError()  # retain the inherited v1/v2 reader ceiling
            legacy_store, messages = _ImportStore(value, raw), []
            legacy = v2.Library(legacy_store,
                lambda at: [dict(p, targets=deepcopy(v2.TARGETS)) for p in self.factory(at)],
                lock=self.lock, capture=lambda: None, status=lambda *_: None, apply=lambda _: None,
                clock=self.clock, log=messages.append)
            settings, last_end = legacy.load()
            if messages:
                raise ValueError()
            state = self._defaults()
            state.update(deepcopy(legacy.state), settings=settings, last_end=last_end)
            for scene in state["scenes"]:
                scene.pop("targets")
                state["scene_targets"][scene["id"]] = deepcopy(v2.TARGETS)
            self._validate(state)
            self.state = state
            self.store.legacy[2 if version == 2 else 1] = raw
        except Exception:
            self.invalid = True
            self.log(INVALID_STATE)

    def _from_view(self, candidate):
        # A detached API candidate must be based on the committed revision even
        # when compatibility callers omit expect; never overwrite a newer map.
        if (not isinstance(candidate, dict) or type(candidate.get("library_revision")) is not int
                or candidate["library_revision"] != self.state["library_revision"]):
            raise AdapterError("stale")
        state = deepcopy(self.state)
        if candidate.keys() != self._view(self.state).keys():
            raise AdapterError("bad-request")
        programs, hidden = candidate["programs"], candidate["hidden_programs"]
        if (not isinstance(programs, list) or not isinstance(hidden, list)
                or any(not isinstance(p, dict) or p.keys() != ENTRY_KEYS for p in programs + hidden)
                or len({p["id"] for p in programs + hidden}) != len(programs + hidden)
                or {p["id"] for p in programs + hidden if not own_id(p["id"])} != set(self.factory_ids)
                or any(own_id(p["id"]) for p in hidden)):
            raise AdapterError("bad-request")
        state.update(scenes=[deepcopy(p) for p in programs if own_id(p["id"])],
            hidden_builtins=[sid for sid in self.factory_ids if any(p["id"] == sid for p in hidden)],
            builtin_overrides=deepcopy(candidate["builtin_overrides"]),
            scene_targets=deepcopy(candidate["scene_targets"]), layout_overlays=deepcopy(candidate["layout_overlays"]))
        for sid, targets in state["scene_targets"].items():
            old = self.state["scene_targets"].get(sid)
            if old is None and targets != v2.TARGETS:
                raise AdapterError("bad-request")
            for lid, target in targets.items():
                if lid != "pendant" and lid not in self.configs and (old is None or old.get(lid) != target):
                    raise AdapterError("bad-request")
        for lid, overlay in state["layout_overlays"].items():
            if lid not in self.configs and overlay != self.state["layout_overlays"].get(lid):
                raise AdapterError("bad-request")
        # Complete stored shapes, while API candidates carry pendant prefs in
        # light_states for its playback projection (root is the disk authority).
        for lid, prefs in candidate["light_states"].items():
            if lid != "pendant" and lid not in self.configs and prefs != self.state["light_states"].get(lid):
                raise AdapterError("bad-request")
            allowed = CONNECTION_KEYS | {"favourites", "chosen"} if lid == "pendant" else LIGHT_KEYS
            if not isinstance(prefs, dict) or prefs.keys() - allowed:
                raise AdapterError("bad-request")
            complete = deepcopy(state["light_states"].get(lid, self._default_light(lid)))
            if lid == "pendant":
                for key in ("favourites", "chosen"):
                    if key in prefs:
                        state[key] = deepcopy(prefs[key])
                complete.update({k: deepcopy(v) for k, v in prefs.items() if k in CONNECTION_KEYS})
            else:
                complete.update(deepcopy(prefs))
            state["light_states"][lid] = complete
        state["library_revision"] += 1
        canonical = self._view(state)
        if programs != canonical["programs"] or hidden != canonical["hidden_programs"]:
            raise AdapterError("bad-request")
        return state

    def _capture(self):
        return deepcopy(self.capture()) if self.capture else {}

    def _rebase(self, staged, runtime, *, at=None):
        state, effects = deepcopy(staged), {}
        view = self._view(state)
        known = {p["id"] for p in view["programs"] + view["hidden_programs"]}
        visible = {p["id"] for p in view["programs"]}
        previous = self._view(self.state)
        unavailable = {p["id"] for p in previous["programs"]} - visible
        replacement = next((p for p in view["programs"] if p["id"] == "rainbow"),
                           next(iter(view["programs"]), None))
        for lid, current in runtime.items():
            if not identifier(lid) or self.configs and lid not in self.configs:
                raise ValueError()
            settings, last = deepcopy(current["settings"]), deepcopy(current["last_end"])
            selected = settings["program"]
            stop = selected in unavailable
            clear = stop or bool(current.get("sent") and current["sent"].get("program") in unavailable)
            if stop:
                if current.get("running"):
                    last = public_times(dict(at=self.clock() if at is None else at, reason="user", look="none"))
                selected_replacement = replacement
                if selected not in known and selected_replacement is None:
                    selected_replacement = next(iter(view["hidden_programs"]), None)
                if selected_replacement:
                    settings.update(program=selected_replacement["id"], **{k: selected_replacement[k] for k in ("transition", "plays", "direction")})
            if settings["program"] not in known:
                raise ValueError()
            if lid == "pendant":
                state.update(settings=settings, last_end=last)
            else:
                prefs = state["light_states"].setdefault(lid, self._default_light(lid))
                prefs.update(settings=settings, last_end=last)
            repaint = False
            if current.get("running") and not stop:
                old = next(p for p in previous["programs"] + previous["hidden_programs"] if p["id"] == selected)
                new = next(p for p in view["programs"] + view["hidden_programs"] if p["id"] == selected)
                repaint = any(old[k] != new[k] for k in ("kind", "colours"))
            effects[lid] = dict(settings=settings, last_end=last, stop=stop, clear_sent=clear, repaint=repaint)
        # Inactive historical preferences also must not retain deleted IDs.
        # They never produce runtime effects or become active through a save.
        stored = [("pendant", state)] + [(lid, p) for lid, p in state["light_states"].items() if lid != "pendant"]
        for lid, prefs in stored:
            if lid in runtime:
                continue
            if prefs["settings"]["program"] not in known or prefs["settings"]["program"] in unavailable:
                selected_replacement = replacement
                if prefs["settings"]["program"] not in known and selected_replacement is None:
                    selected_replacement = next(iter(view["hidden_programs"]), None)
                if selected_replacement:
                    prefs["settings"].update(program=selected_replacement["id"], **{k: selected_replacement[k] for k in ("transition", "plays", "direction")})
        self._validate(state)
        if self.project:
            from .api_v3 import encode_response
            proposed = self._view(state)
            proposed["library_pending"] = False
            encode_response(self.project(proposed, deepcopy(effects)))
        return state, effects

    def _expect(self, expect):
        if expect is not None:
            if not integer(expect, 0, MAX_REVISION):
                raise AdapterError("bad-request")
            if expect != self.state["library_revision"]:
                raise AdapterError("stale")

    def commit(self, candidate, *, expect, deadline, clock, transaction=None):
        fence = _Fence(deadline, clock)
        if not self.serial.acquire(timeout=fence.remaining()):
            raise AdapterError("persistence-failed")
        try:
            with self.lock:
                self._expect(expect)
                if self.state["library_revision"] == MAX_REVISION:
                    raise AdapterError("bad-request")
                if self.invalid or self.repair_pending:
                    raise AdapterError("persistence-failed")
                fence.check()
                try:
                    staged = self._from_view(candidate)
                    if transaction is not None:
                        transaction.validate()
                    self._prepare(staged, transaction)  # validation/size before any I/O
                except AdapterError:
                    raise
                except (ValueError, KeyError, TypeError, UnicodeError, RecursionError, OverflowError):
                    raise AdapterError("bad-request") from None
                self.pending = True
                self._active = fence
            worker = threading.Thread(target=self._commit_worker, args=(staged, expect, fence, transaction), daemon=True)
            try:
                worker.start()
            except Exception:
                with self.lock:
                    self.pending = False
                    self._active = None
                raise AdapterError("persistence-failed") from None
            fence.done.wait(fence.remaining())
            with fence.guard:
                if not fence.done.is_set():
                    fence.rejected = True
                    with self.lock:
                        self.pending, self.repair_pending = False, True
                        self._active = None
                    raise AdapterError("persistence-failed")
                if fence.error:
                    raise AdapterError(fence.error)
        finally:
            self.serial.release()

    def _commit_worker(self, staged, expect, fence, transaction=None):
        acquired, published, wrote_candidate = False, False, False
        refusal = None
        def revalidate():
            nonlocal refusal
            if transaction is not None:
                try:
                    transaction.validate()
                except AdapterError as error:
                    refusal = error.word
                    raise
        try:
            at = self.clock()
            acquired = self.store.writer.acquire(timeout=fence.remaining())
            if not acquired:
                raise AdapterError("persistence-failed")
            for _ in range(MAX_REBASE_WRITES):
                fence.check()
                with self.lock:
                    self._expect(expect)
                    revalidate()
                    snapshot, effects = self._prepare(staged, transaction, at=at)
                self.store.write(snapshot, fence=fence.check)
                wrote_candidate = True
                # guard and state lock serialize timeout rejection with publish.
                with fence.guard, self.lock:
                    fence.check()
                    self._expect(expect)
                    revalidate()
                    current, effects = self._prepare(staged, transaction, at=at)
                    if current != snapshot:
                        continue
                    revalidate()
                    fence.check()
                    self.state = snapshot
                    published = True
                    if transaction is not None:
                        transaction.apply(effects)
                    elif self.apply:
                        self.apply(deepcopy(effects))
                    self.pending = False
                    self._active = None
                    self._persistence_result(True)
                    fence.done.set()
                    return
            raise AdapterError("persistence-failed")
        except Exception as error:
            word = ("internal" if published else refusal if refusal is not None else "stale" if isinstance(error, AdapterError)
                    and error.word == "stale" else "persistence-failed")
            needs_repair = wrote_candidate or isinstance(error, SnapshotFailure) and error.replaced
            with fence.guard, self.lock:
                fence.rejected = True
                if self._active is fence:
                    self.pending = False
                    self._active = None
                # A rejected old worker may raise the repair barrier, but only
                # a successful same-writer repair may lower it.
                self.repair_pending = self.repair_pending or needs_repair
                repair = self.repair_pending
                fence.error = word
                fence.done.set()
                self._persistence_result(False)
            if acquired and repair:
                self._repair_owned()
        finally:
            if acquired:
                self.store.writer.release()

    def _repair_owned(self):
        try:
            with self.lock:
                if self.invalid:
                    return False, None
                captured = self._capture()
                snapshot, _ = self._rebase(self.state, captured)
            self.store.write(snapshot)
            with self.lock:
                self.state = snapshot
                self.repair_pending = False
                if self.saved:
                    self.saved(captured)
                self._persistence_result(True)
            return True, captured
        except Exception:
            with self.lock:
                self._persistence_result(False)
            return False, None

    def save_background(self, *, blocking=True, timeout=None):
        """Capture committed data AFTER writer acquisition. Busy keeps dirty.

        Returns (success, captured_runtime). Clear host dirty only if its current
        capture still equals the returned value. No library revision increment.
        """
        if timeout is not None and not blocking:
            raise ValueError("timeout requires blocking")
        acquired = (self.store.writer.acquire(timeout=max(0, timeout)) if timeout is not None
                    else self.store.writer.acquire(blocking=blocking))
        if not acquired:
            return False, None
        try:
            return self._repair_owned()
        finally:
            self.store.writer.release()

    def repair(self, *, blocking=True, timeout=None):
        return self.save_background(blocking=blocking, timeout=timeout)[0]


class Layouts(ControllerLayouts):
    """Use shared staging/composition; restore checks current Hue membership.

    No second layout algorithm or persisted device cache is introduced here.
    """
