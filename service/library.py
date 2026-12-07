"""V2 library transactions; no network, devices, startup saves or playback.

The host supplies its state lock and small, lock-held callbacks. See
docs/library-integration.md before connecting this module to an HTTP controller.
"""

import json
import math
import os
import re
import secrets
import stat
import threading
import time
from copy import deepcopy
from datetime import date
from decimal import Decimal


def check_private_json_depth(raw, maximum=64):
    """Bound nesting before decoding, independent of the interpreter's stack.

    Brackets inside strings (including escaped quotes) do not count. Syntax
    and encoding remain the owning decoder's responsibility.
    """
    if not isinstance(raw, str):
        raw = raw.decode(json.detect_encoding(raw), "surrogatepass")
    depth, quoted, escaped = 0, False, False
    for char in raw:
        code = ord(char)
        if quoted:
            if escaped:
                escaped = False
            elif code == 92:
                escaped = True
            elif code == 34:
                quoted = False
        elif code == 34:
            quoted = True
        elif code in (91, 123):
            depth += 1
            if depth > maximum:
                raise ValueError("private JSON depth")
        elif code in (93, 125):
            depth -= 1


MAX_BYTES = 128 * 1024
MAX_BODY = 4096
MAX_REBASE_WRITES = 3
SLOTS = tuple(str(i) for i in range(1, 7))
GROUPS = ("season", "mood", "nature", "colour", "mine")
TARGETS = {"pendant": {"source": "self"}}
RECIPE_KEYS = {"kind", "colours", "tempo", "bri", "transition", "plays", "direction"}
ENTRY_KEYS = RECIPE_KEYS | {"id", "names", "group", "season", "edited", "targets"}
SETTINGS_KEYS = {"light", "program", "round", "brightness", "offset", "duration",
                 "end", "transition", "plays", "direction"}
STORAGE_KEYS = {"storage_version", "library_revision", "settings", "last_end", "scenes",
                "builtin_overrides", "hidden_builtins", "favourites", "chosen"}
ROUTES = {
    "/api/scenes/create": {"scene"},
    "/api/scenes/update": {"id", "scene"},
    "/api/scenes/delete": {"id"},
    "/api/scenes/override": {"id", "scene"},
    "/api/scenes/reset": {"id"},
    "/api/scenes/hide": {"id"},
    "/api/scenes/restore": {"id"},
    "/api/favourites": {"favourites"},
    "/api/chosen": {"chosen"},
}
DEFAULT_SETTINGS = dict(light="pendant", program="rainbow", round=48, brightness=80,
                        offset=0, duration=120, end="default", transition=100,
                        plays="loop", direction="forward")
_BAD_NAME = re.compile(r"[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069\ud800-\udfff]")
_WHITE_SPACE = frozenset("\t\n\v\f\r \u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004"
                         "\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000")


class LibraryError(Exception):
    """Fixed, public refusal; never include payloads or exception text."""

    def __init__(self, code=400, word="bad_request"):
        super().__init__(word)
        self.code, self.word = code, word


class SnapshotFailure(Exception):
    def __init__(self, replaced=False):
        super().__init__("state persistence failed")
        self.replaced = replaced


def integer(value, low, high):
    return type(value) is int and low <= value <= high


def catalogue_number(value, low, high):
    if type(value) not in (int, float) or not low <= value <= high or not math.isfinite(value):
        return False
    # Validate decimal precision without binary-float tolerance or clamping.
    return Decimal(str(value)).as_tuple().exponent >= -4


def revision(value):
    return type(value) is int and value >= 0


def valid_name(value, maximum=32):
    return (isinstance(value, str) and 1 <= len(value) <= maximum
            and not _BAD_NAME.search(value) and any(c not in _WHITE_SPACE for c in value))


def own_id(value):
    return isinstance(value, str) and re.fullmatch(r"mine-[0-9a-f]{16}", value) is not None


def valid_colour(value, positioned=False):
    if not isinstance(value, dict):
        return False
    extra = {"position"} if positioned else set()
    if positioned and ("position" not in value or not catalogue_number(value["position"], 0, 1)):
        return False
    if value.keys() == {"ct"} | extra:
        return integer(value["ct"], 153, 500)
    return (value.keys() == {"hue", "sat"} | extra
            and catalogue_number(value["hue"], 0, 720)
            and catalogue_number(value["sat"], 0, 100))


def valid_recipe(value):
    if not isinstance(value, dict) or not RECIPE_KEYS <= value.keys():
        return False
    colours = value["colours"]
    if not isinstance(colours, list) or not integer(value["bri"], 1, 100):
        return False
    if value["kind"] == "still":
        return (len(colours) == 2 and all(valid_colour(c) for c in colours)
                and value["tempo"] is None and type(value["transition"]) is int
                and value["transition"] == 0 and value["plays"] == "loop"
                and value["direction"] == "forward")
    if (value["kind"] != "moving" or not 2 <= len(colours) <= 8
            or not all(valid_colour(c, True) for c in colours)
            or not integer(value["tempo"], 2, 3600)
            or not integer(value["transition"], 0, 100)
            or value["plays"] not in ("loop", "pingpong")
            or value["direction"] not in ("forward", "reverse")):
        return False
    positions = [c["position"] for c in colours]
    return (all(a < b for a, b in zip(positions, positions[1:]))
            and (value["plays"] != "loop" or positions[-1] - positions[0] < 1))


def valid_scene_input(value):
    return (isinstance(value, dict) and value.keys() == RECIPE_KEYS | {"name"}
            and valid_name(value["name"]) and valid_recipe(value))


def valid_season(value):
    if value is None:
        return True
    if not isinstance(value, dict) or value.keys() != {"from", "to"}:
        return False
    try:
        if any(not isinstance(v, str) or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", v) is None
               for v in value.values()):
            return False
        return 0 <= (date.fromisoformat(value["to"]) - date.fromisoformat(value["from"])).days <= 92
    except ValueError:
        return False


def valid_entry(value):
    """One validator for factory, effective overrides, own scenes and imports."""
    if (not isinstance(value, dict) or value.keys() != ENTRY_KEYS
            or not isinstance(value["id"], str)
            or re.fullmatch(r"[a-z0-9-]{1,24}", value["id"]) is None
            or value["group"] not in GROUPS or not valid_recipe(value)
            or not isinstance(value["names"], dict) or value["names"].keys() != {"en", "de"}
            or not all(valid_name(n) for n in value["names"].values())
            or not valid_season(value["season"]) or type(value["edited"]) is not bool
            or value["targets"] != TARGETS):
        return False
    if own_id(value["id"]) != (value["group"] == "mine"):
        return False
    if value["group"] == "mine":
        return (value["season"] is None and not value["edited"]
                and value["names"]["en"] == value["names"]["de"])
    return value["id"] != "birthday" or value["season"] is None


def valid_catalogue(programs, hidden_programs=()):
    if not isinstance(programs, list) or not isinstance(hidden_programs, (list, tuple)):
        return False
    entries = programs + list(hidden_programs)
    if len(entries) > 63 or len(hidden_programs) > 31 or not all(valid_entry(p) for p in entries):
        return False
    if (len({p["id"] for p in entries}) != len(entries)
            or sum(p["group"] == "mine" for p in entries) > 32
            or sum(p["group"] != "mine" for p in entries) > 31
            or any(p["group"] == "mine" for p in hidden_programs)):
        return False
    return all([GROUPS.index(p["group"]) for p in part] ==
               sorted(GROUPS.index(p["group"]) for p in part)
               for part in (programs, hidden_programs))


def default_favourites():
    return [dict(id=slot, name=name, colour=colour) for slot, name, colour in zip(
        SLOTS, ("Daylight", "Cool", "Neutral", "Warm", "Candle", "Amber"),
        ({"ct": 165}, {"ct": 220}, {"ct": 270}, {"ct": 370}, {"ct": 455}, {"hue": 30, "sat": 70}))]


def valid_favourites(value):
    return (isinstance(value, list) and len(value) == 6 and all(
        isinstance(f, dict) and f.keys() == {"id", "name", "colour"} and f["id"] == slot
        and valid_name(f["name"]) and valid_colour(f["colour"]) for slot, f in zip(SLOTS, value)))


def canonical_end(value):
    if value in ("default", "warm"):
        return "default"
    if value == "off":
        return "off"
    raise LibraryError()


def capture_look(look, favourites, chosen):
    """Capture once at intent creation; keep this result for every retry."""
    look = canonical_end(look)
    if look == "off":
        return {"state": "OFF", "transition": 2}
    if not valid_favourites(favourites) or chosen not in SLOTS:
        raise LibraryError()
    colour = deepcopy(favourites[SLOTS.index(chosen)]["colour"])
    payload = (dict(color_temp=colour["ct"]) if "ct" in colour else
               dict(color=dict(hue=round(colour["hue"] % 360, 1) % 360,
                               saturation=colour["sat"])))
    return dict(state="ON", brightness=200, transition=2, **payload)


def valid_settings(value, known):
    return (isinstance(value, dict) and value.keys() == SETTINGS_KEYS
            and value["light"] == "pendant" and isinstance(value["program"], str)
            and value["program"] in known and integer(value["round"], 2, 3600)
            and integer(value["brightness"], 1, 100) and integer(value["offset"], 0, 359)
            and integer(value["duration"], 0, 1440) and value["end"] in ("default", "off")
            and integer(value["transition"], 0, 100) and value["plays"] in ("loop", "pingpong")
            and value["direction"] in ("forward", "reverse"))


def valid_last_end(value):
    return value is None or (
        isinstance(value, dict) and value.keys() == {"at", "reason", "look"}
        and type(value["at"]) in (int, float) and math.isfinite(value["at"])
        and value["reason"] in ("user", "timer", "foreign", "shutdown")
        and value["look"] in ("default", "off", "none"))


def encode_status(value):
    """Use these exact bytes for both preflight and HTTP response serialization."""
    encoded = json.dumps(value, allow_nan=False, ensure_ascii=True).encode("utf-8")
    if len(encoded) > MAX_BYTES:
        raise LibraryError()
    return encoded


class OperationLedger:
    """Optional shared three-lane ledger for hosts without an existing ledger."""

    def __init__(self):
        self.clients = {}

    def consume(self, operation, lane):
        # Host holds its state lock. Parsing happens before dispatch.
        if operation is None:
            return
        client, number = operation
        previous = self.clients.pop(client, {})
        self.clients[client] = previous
        if len(self.clients) > 32:
            self.clients.pop(next(iter(self.clients)))
        if number <= previous.get(lane, 0):
            raise LibraryError(409, "stale")
        previous[lane] = number


def parse_operation(values):
    if not values:
        return None
    if len(values) != 1 or not isinstance(values[0], str):
        raise LibraryError()
    match = re.fullmatch(r"([0-9a-f]{16})\.([1-9][0-9]{0,8})", values[0])
    if match is None:
        raise LibraryError()
    return match[1], int(match[2])


def _json_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError()
        value[key] = item
    return value


def parse_body(body):
    if not isinstance(body, bytes) or not 0 < len(body) <= MAX_BODY:
        raise LibraryError()
    try:
        value = json.loads(body.decode("utf-8"), object_pairs_hook=_json_object,
                           parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except (ValueError, UnicodeError, RecursionError):
        raise LibraryError() from None


class SnapshotStore:
    """One instance/writer for *all* library and background replacements."""

    def __init__(self, state_dir):
        # DynamicUser/StateDirectory may expose a symlink to private/<name>.
        # Resolve that trusted configuration once; never follow snapshot links.
        self.state_dir = os.path.realpath(state_dir)
        self.writer = threading.Lock()
        self.legacy_bytes = None

    def _directory(self):
        return os.open(self.state_dir, os.O_RDONLY | os.O_DIRECTORY)

    def _sync(self, fd):
        os.fsync(fd)

    def _replace(self, *args, **kwargs):
        os.replace(*args, **kwargs)

    def cleanup(self):
        """Startup only: sweep this writer's regular, user-owned crash residue."""
        directory = self._directory()
        try:
            for name in os.listdir(directory):
                if re.fullmatch(r"\.settings-(?:backup-)?[0-9a-f]{32}", name) is None:
                    continue
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid():
                    os.unlink(name, dir_fd=directory)
        finally:
            os.close(directory)

    def read(self):
        directory = self._directory()
        try:
            fd = os.open("settings.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError()
                data = stream.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise ValueError()
            check_private_json_depth(data)
            value = json.loads(data.decode("utf-8"), object_pairs_hook=_json_object,
                               parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            return value, data
        finally:
            os.close(directory)

    @staticmethod
    def _regular_or_missing(directory, name):
        try:
            if not stat.S_ISREG(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode):
                raise ValueError()
        except FileNotFoundError:
            pass

    def _backup(self, directory):
        if self.legacy_bytes is None:
            return
        name = "settings-v1.json"
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            fd = None
        if fd is not None:
            # A prior create may have reached disk before directory fsync.
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError()
                self._sync(stream.fileno())
            self._sync(directory)
            self.legacy_bytes = None
            return
        temporary = ".settings-backup-" + secrets.token_hex(16)
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(self.legacy_bytes)
                stream.flush()
                self._sync(stream.fileno())
            # Create-only publication: a crash never leaves a partial backup.
            os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory,
                    follow_symlinks=False)
            self._sync(directory)
            self.legacy_bytes = None
        finally:
            os.unlink(temporary, dir_fd=directory)

    def write(self, snapshot):
        """Caller holds writer. A post-replace failure requires committed repair."""
        temporary, directory, replaced = None, None, False
        try:
            data = encode_status(snapshot)
            directory = self._directory()
            self._regular_or_missing(directory, "settings.json")
            self._backup(directory)
            candidate = ".settings-" + secrets.token_hex(16)
            fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
            temporary = candidate
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                self._sync(stream.fileno())
            self._replace(temporary, "settings.json", src_dir_fd=directory, dst_dir_fd=directory)
            replaced = True
            self._sync(directory)
        except Exception:
            raise SnapshotFailure(replaced) from None
        finally:
            if directory is not None:
                if temporary is not None and not replaced:
                    try:
                        os.unlink(temporary, dir_fd=directory)
                    except OSError:
                        pass
                os.close(directory)


def _entry(scene, pid, factory=None):
    result = {key: deepcopy(scene[key]) for key in RECIPE_KEYS}
    result.update(id=pid, names=dict(en=scene["name"], de=scene["name"]),
                  group=factory["group"] if factory else "mine",
                  season=deepcopy(factory["season"]) if factory else None,
                  edited=factory is not None, targets=deepcopy(TARGETS))
    return result


class Library:
    """Privately stage library writes and publish them only after durable save.

    capture() -> detached {settings, last_end, running, sent}.
    status(view, effects) -> complete projected StatusV2, without mutation.
    apply(effects) -> apply only the returned controller effects, without I/O.
    All callbacks run with lock held. No callback may acquire store.writer.
    """

    def __init__(self, store, factory, *, lock, capture, status, apply,
                 consume=None, stale_exception=(), clock=time.time, log=lambda _: None,
                 monotonic=time.monotonic):
        self.store, self.factory, self.lock = store, factory, lock
        self.capture, self.make_status, self.apply = capture, status, apply
        self.consume = consume or OperationLedger().consume
        self.stale_exception = stale_exception
        self.clock, self.log = clock, log
        self.monotonic = monotonic
        self.retry_at, self.retry_delay = 0.0, 1.0
        self.failure_streak = False
        self.serial = threading.Lock()
        self.pending = False
        self.repair_pending = False
        self.state = dict(library_revision=0, scenes=[], builtin_overrides={}, hidden_builtins=[],
                          favourites=default_favourites(), chosen="4")
        baseline = self._baseline()
        if (len(baseline) != 31 or not valid_catalogue(baseline)
                or any(p["group"] == "mine" or p["edited"] for p in baseline)
                or "rainbow" not in {p["id"] for p in baseline}):
            raise ValueError("invalid factory catalogue")
        self.factory_ids = tuple(p["id"] for p in baseline)

    def _persistence_result(self, success):
        # Caller holds the sole writer and the state lock. Maintenance uses
        # monotonic deadlines; explicit library requests still attempt once.
        if success:
            if self.failure_streak:
                self.log("farbspiel: state persistence recovered")
            self.retry_at, self.retry_delay = 0.0, 1.0
            self.failure_streak = False
        else:
            if not self.failure_streak:
                self.log("farbspiel: state persistence failed")
            self.failure_streak = True
            self.retry_at = self.monotonic() + self.retry_delay
            self.retry_delay = min(60.0, self.retry_delay * 2)

    def _baseline(self):
        return deepcopy(self.factory(self.clock()))

    def _view(self, state):
        visible, hidden = [], []
        for base in self._baseline():
            scene = state["builtin_overrides"].get(base["id"])
            effective = _entry(scene, base["id"], base) if scene else base
            (hidden if base["id"] in state["hidden_builtins"] else visible).append(effective)
        visible.extend(deepcopy(state["scenes"]))
        return dict(programs=visible, hidden_programs=hidden,
                    favourites=deepcopy(state["favourites"]), chosen=state["chosen"],
                    library_revision=state["library_revision"], library_pending=self.pending)

    def view(self):
        """Host holds state lock; return copies of committed state only."""
        return self._view(self.state)

    def _validate_state(self, state):
        if (not revision(state["library_revision"])
                or not isinstance(state["scenes"], list)
                or any(not valid_entry(p) or p["group"] != "mine" for p in state["scenes"])
                or not isinstance(state["builtin_overrides"], dict)
                or any(pid not in self.factory_ids or not valid_scene_input(scene)
                       for pid, scene in state["builtin_overrides"].items())
                or not isinstance(state["hidden_builtins"], list)
                or state["hidden_builtins"] != [p for p in self.factory_ids if p in state["hidden_builtins"]]
                or not valid_favourites(state["favourites"]) or state["chosen"] not in SLOTS):
            raise LibraryError()
        view = self._view(state)
        if not valid_catalogue(view["programs"], view["hidden_programs"]):
            raise LibraryError()
        return view

    def _snapshot(self, state, settings, last_end):
        return dict(storage_version=2, settings=deepcopy(settings), last_end=deepcopy(last_end),
                    **deepcopy(state))

    def load(self):
        """Startup only: sweep crash residue, validate file, never start playback.

        Returns (settings, last_end) for the host to install idle. Invalid or
        missing files return defaults. Existing invalid bytes are retained.
        """
        try:
            with self.store.writer:
                self.store.cleanup()
        except FileNotFoundError:
            pass
        except Exception:
            self.log("farbspiel: temporary state cleanup failed")
        try:
            data, raw = self.store.read()
            if not isinstance(data, dict):
                raise ValueError()
            if "storage_version" not in data:
                settings, last_end = self._import_v1(data)
                self.store.legacy_bytes = raw
                return settings, last_end
            if type(data["storage_version"]) is not int or data["storage_version"] != 2 or data.keys() != STORAGE_KEYS:
                raise ValueError()
            state = {key: deepcopy(data[key]) for key in self.state}
            view = self._validate_state(state)
            known = {p["id"] for p in view["programs"] + view["hidden_programs"]}
            if not valid_settings(data["settings"], known) or not valid_last_end(data["last_end"]):
                raise ValueError()
            self.state = state
            return deepcopy(data["settings"]), deepcopy(data["last_end"])
        except FileNotFoundError:
            pass
        except Exception:
            self.log("farbspiel: saved state invalid; using defaults")
        return deepcopy(DEFAULT_SETTINGS), None

    def _import_v1(self, data):
        if data.keys() != {"settings", "last_end"}:
            raise ValueError()
        settings, last = deepcopy(data["settings"]), deepcopy(data["last_end"])
        if (not isinstance(settings, dict)
                or settings.keys() != {"program", "round", "brightness", "offset", "duration", "end"}
                or not isinstance(settings["program"], str) or settings["program"] not in self.factory_ids
                or not integer(settings["round"], 8, 300) or not integer(settings["brightness"], 5, 100)
                or type(settings["offset"]) is not int or settings["offset"] not in (0, 90, 180)
                or type(settings["duration"]) is not int or settings["duration"] not in (0, 15, 30, 60, 120, 180)
                or settings["end"] not in ("warm", "default", "off")):
            raise ValueError()
        settings["end"] = canonical_end(settings["end"])
        settings["light"] = "pendant"
        base = next(p for p in self._baseline() if p["id"] == settings["program"])
        settings.update({key: base[key] for key in ("transition", "plays", "direction")})
        if isinstance(last, dict) and last.get("look") == "warm":
            last["look"] = "default"
        if not valid_last_end(last):
            raise ValueError()
        return settings, last

    def _stage(self, path, value):
        required = ROUTES[path] | {"contract_version"}
        optional = {"expect"} | ({"light"} if path in ("/api/favourites", "/api/chosen") else set())
        if (not required <= value.keys() or value.keys() - required - optional
                or type(value["contract_version"]) is not int or value["contract_version"] != 2
                or ("expect" in value and not revision(value["expect"]))
                or ("light" in value and value["light"] != "pendant")):
            raise LibraryError()
        self._expect(value)
        state = deepcopy(self.state)
        action, pid, generated = path.rsplit("/", 1)[-1], value.get("id"), None
        if "scene" in value and not valid_scene_input(value["scene"]):
            raise LibraryError()
        own = {p["id"] for p in state["scenes"]}
        if action == "create":
            if len(own) >= 32:
                raise LibraryError()
            while True:
                generated = "mine-" + secrets.token_hex(8)
                if generated not in own and generated not in self.factory_ids:
                    break
            state["scenes"].append(_entry(value["scene"], generated))
        elif action in ("update", "delete"):
            if not isinstance(pid, str) or pid not in own:
                raise LibraryError()
            index = next(i for i, p in enumerate(state["scenes"]) if p["id"] == pid)
            if action == "update":
                state["scenes"][index] = _entry(value["scene"], pid)
            else:
                state["scenes"].pop(index)
        elif action in ("override", "reset", "hide", "restore"):
            if not isinstance(pid, str) or pid not in self.factory_ids:
                raise LibraryError()
            if action == "override":
                state["builtin_overrides"][pid] = deepcopy(value["scene"])
            elif action == "reset":
                state["builtin_overrides"].pop(pid, None)
            else:
                hidden = set(state["hidden_builtins"])
                hidden.add(pid) if action == "hide" else hidden.discard(pid)
                state["hidden_builtins"] = [p for p in self.factory_ids if p in hidden]
        elif action == "favourites":
            if not valid_favourites(value["favourites"]):
                raise LibraryError()
            state["favourites"] = deepcopy(value["favourites"])
        elif action == "chosen":
            if value["chosen"] not in SLOTS:
                raise LibraryError()
            state["chosen"] = value["chosen"]
        state["library_revision"] += 1
        self._validate_state(state)
        return state, generated

    def _expect(self, value):
        if "expect" in value and value["expect"] != self.state["library_revision"]:
            raise LibraryError(409, "stale")

    def _effects(self, path, value, view, runtime, at):
        """Controller instructions, recalculated against current committed runtime."""
        effects = dict(settings=deepcopy(runtime["settings"]), last_end=deepcopy(runtime["last_end"]),
                       stop=False, clear_sent=False, repaint=False)
        pid, action = value.get("id"), path.rsplit("/", 1)[-1]
        selected = runtime["settings"]["program"]
        visible = {p["id"]: p for p in view["programs"]}
        all_entries = {p["id"]: p for p in view["programs"] + view["hidden_programs"]}
        removing = action == "delete" or (action == "hide" and pid not in self.state["hidden_builtins"])
        if removing:
            effects["clear_sent"] = bool(runtime["sent"] and runtime["sent"]["program"] == pid)
            if selected == pid:
                effects.update(stop=True, clear_sent=True)
                replacement = (visible.get("rainbow") or next(iter(visible.values()), None)
                               or all_entries["rainbow" if action == "delete" else selected])
                effects["settings"]["program"] = replacement["id"]
                for key in ("transition", "plays", "direction"):
                    effects["settings"][key] = replacement[key]
                if runtime["running"]:
                    effects["last_end"] = dict(at=at, reason="user", look="none")
        elif action in ("update", "override", "reset") and selected == pid and runtime["running"]:
            before_view = self.view()
            before = next(p for p in before_view["programs"] + before_view["hidden_programs"] if p["id"] == pid)
            after = all_entries[pid]
            effects["repaint"] = any(before[key] != after[key] for key in ("kind", "colours"))
        if not valid_settings(effects["settings"], all_entries) or not valid_last_end(effects["last_end"]):
            raise LibraryError()
        return effects

    def _prepare(self, path, value, state, at):
        view = self._validate_state(state)
        effects = self._effects(path, value, view, self.capture(), at)
        # Bound the successful status too ("false" is longer than "true").
        view["library_pending"] = False
        projected = self.make_status(view, effects)
        encode_status(projected)
        snapshot = self._snapshot(state, effects["settings"], effects["last_end"])
        # Storage is bounded too; refuse oversize candidates before starting I/O.
        encode_status(snapshot)
        return effects, snapshot, projected

    def request(self, path, value, operation=None):
        """Return (HTTP code, JSON body); callers retain their HTTP safety checks."""
        if path not in ROUTES:
            return 404, {"error": "bad_request"}
        if not isinstance(value, dict):
            return 400, {"error": "bad_request"}
        try:
            return self._transact(path, deepcopy(value), operation)
        except LibraryError as error:
            return error.code, {"error": error.word}
        except Exception:
            self.log("farbspiel: HTTP request failed")
            return 500, {"error": "internal"}

    def _transact(self, path, value, operation):
        # Never wait for these serialization locks while holding the state lock.
        with self.serial:
            with self.lock:
                try:
                    self.consume(operation, "library")
                except self.stale_exception:
                    raise LibraryError(409, "stale") from None
                state, generated = self._stage(path, value)
                if self.repair_pending:
                    raise LibraryError(500, "persistence_failed")
                self.pending = True
            try:
                with self.store.writer:
                    wrote_candidate = False
                    try:
                        for attempt in range(MAX_REBASE_WRITES):
                            with self.lock:
                                self._expect(value)
                                at = self.clock()
                                effects, snapshot, _ = self._prepare(path, value, state, at)
                            self.store.write(snapshot)
                            wrote_candidate = True
                            with self.lock:
                                self._expect(value)
                                latest, rebased, status = self._prepare(path, value, state, at)
                                # Independent settings presses remain dirty on
                                # the host; they need not hold up a library ack.
                                coupled = ("program", "transition", "plays", "direction")
                                if (any(rebased["settings"][k] != snapshot["settings"][k] for k in coupled)
                                        or rebased["last_end"] != snapshot["last_end"]):
                                    continue
                                self.state = state
                                try:
                                    self.apply(latest)
                                except Exception:
                                    # Callback errors have unknown outcomes,
                                    # even if they reuse a public refusal type.
                                    raise RuntimeError("host callback failed") from None
                                self.pending = False
                                self._persistence_result(True)
                                # Return the validated projection from this same
                                # lock boundary; never refuse after publication
                                # because a fresh clock/phase serialization grew.
                                return (201, dict(id=generated, status=status)) if generated else (200, status)
                        raise LibraryError(500, "persistence_failed")
                    except SnapshotFailure as failure:
                        with self.lock:
                            self._persistence_result(False)
                        if failure.replaced or wrote_candidate:
                            with self.lock:
                                self.repair_pending = True
                            self._repair_locked()
                        raise LibraryError(500, "persistence_failed") from None
                    except LibraryError:
                        # A candidate may have reached disk before a rebase
                        # becomes invalid. Repair the committed state too.
                        if wrote_candidate:
                            with self.lock:
                                self.repair_pending = True
                            repaired = self._repair_locked()
                            if not repaired:
                                raise LibraryError(500, "persistence_failed") from None
                        raise
                    except Exception:
                        if wrote_candidate:
                            with self.lock:
                                self.repair_pending = True
                            self._repair_locked()
                        raise
            finally:
                with self.lock:
                    self.pending = False

    def _repair_locked(self):
        # Caller holds the sole writer; take a fresh committed snapshot.
        with self.lock:
            runtime = self.capture()
            snapshot = self._snapshot(self.state, runtime["settings"], runtime["last_end"])
        try:
            self.store.write(snapshot)
        except SnapshotFailure:
            with self.lock:
                self._persistence_result(False)
            return False
        with self.lock:
            self.repair_pending = False
            self._persistence_result(True)
        return True

    def repair(self, *, blocking=True):
        """Repair committed state; blocking=False returns False if writer is busy."""
        if not self.store.writer.acquire(blocking=blocking):
            return False
        try:
            return self._repair_locked()
        finally:
            self.store.writer.release()

    def save_background(self, *, blocking=True, timeout=None):
        """Worker save: capture AFTER writer acquisition, preserve in-memory intents.

        Return (success, saved_runtime) so the host clears dirty only if its
        current persisted fields still match. With blocking=False, a busy writer
        returns (False, None): keep dirty and try again next tick.
        """
        # Shutdown may wait for writer ownership within its shared drain budget.
        acquired = (self.store.writer.acquire(timeout=max(0, timeout)) if timeout is not None
                    else self.store.writer.acquire(blocking=blocking))
        if not acquired:
            return False, None
        try:
            with self.lock:
                runtime = self.capture()
                snapshot = self._snapshot(self.state, runtime["settings"], runtime["last_end"])
            try:
                self.store.write(snapshot)
            except SnapshotFailure as failure:
                with self.lock:
                    self._persistence_result(False)
                    if failure.replaced:
                        self.repair_pending = True
                return False, runtime
            with self.lock:
                self.repair_pending = False
                self._persistence_result(True)
            return True, runtime
        finally:
            self.store.writer.release()
