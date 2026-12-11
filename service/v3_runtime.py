"""Opt-in, private v3 composition. Importing this module performs no I/O.

No discovery or implicit transport fallback. Credentials are opened only by the
running service, never by configuration diagnostics. Production uses storage-v3;
tests may explicitly inject a non-durable library through library_factory.
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from decimal import Decimal, ROUND_HALF_EVEN
import errno
import fcntl
import importlib
import ipaddress
import inspect
import json
import logging
import math
import os
from pathlib import Path
from collections import deque
from queue import Empty, SimpleQueue
import re
import stat
import tempfile
import threading
import time

from . import api_v3
from . import library_v3
from .adapters.base import (ERROR_STATUS, AdapterConfig, AdapterError, AdapterSnapshot, Capabilities,
    ColourFrame, ConnectionTruth, DispatchContext, DispatchResult, Effects, Layout,
    Moment, PrivateStateError, RouteObservation, Sample, check_private_json_depth,
    connection_truth, public_interval, public_times, revision, valid_text)
from .lights import DeviceRef, KINDS, LightConfig, LightRegistry

SWITCH = "FARBSPIEL_V3_ENABLED"
CONFIG = "FARBSPIEL_V3_CONFIG_FILE"
STATE = "STATE_DIRECTORY"
MAX_CONFIG_BYTES = 131072
LOGGER = logging.getLogger(__name__)
OPTIONAL_ADAPTERS = {"hue": "hue", "lametric-sky": "lametric_sky", "pendant": "pendant"}
SCHEDULER_SURFACES = frozenset(("health", "current", "layout", "effect-list", "reconcile",
                                "tick", "guard", "pairing", "hue-guard", "events"))
_CONFIGURATION_CONTEXT = ContextVar("v3_configuration", default=("runtime-build", "-", "runtime"))


def enabled(environ=None):
    return (os.environ if environ is None else environ).get(SWITCH) == "1"


def clock():
    return Moment(time.time(), time.monotonic())


class ConfigurationError(ValueError):
    """Fixed value-free diagnostic; never format a private input/exception."""
    def __init__(self, *, check="invalid", field=None):
        self.stage, self.light, current_field = _CONFIGURATION_CONTEXT.get()
        self.field, self.check = current_field if field is None else field, check
        super().__init__(f"invalid v3 configuration field={self.field} check={self.check}")

    def log_startup(self, log):
        log("farbspiel: startup failed: configuration "
            f"stage={self.stage} light={self.light} field={self.field} check={self.check}")


@contextmanager
def _configuration(stage=None, *, light=None, field=None):
    """Capture only code-owned labels and a validated public light identifier.

    Convert exceptions before resetting the context; outer wrappers preserve
    ConfigurationError rather than replacing its reason. Never inspect text.
    """
    previous = _CONFIGURATION_CONTEXT.get()
    token = _CONFIGURATION_CONTEXT.set(tuple(new if new is not None else old
        for new, old in zip((stage, light, field), previous)))
    try:
        yield
    except ConfigurationError as error:
        # Refusals raised inside another handler can retain private inputs.
        error.__cause__ = None
        error.__context__ = None
        error.__suppress_context__ = True
        raise
    except Exception as error:
        check = ("missing" if isinstance(error, (FileNotFoundError, KeyError)) else
                 "access" if isinstance(error, PermissionError) else
                 "symlink" if isinstance(error, OSError) and error.errno == errno.ELOOP else
                 "busy" if (_CONFIGURATION_CONTEXT.get()[2] == "runtime.lock"
                            and isinstance(error, OSError)
                            and error.errno in (errno.EAGAIN, errno.EWOULDBLOCK)) else "invalid")
        raise ConfigurationError(check=check) from None
    finally:
        _CONFIGURATION_CONTEXT.reset(token)


def _public_light_id(row):
    value = row.get("id") if isinstance(row, dict) else None
    return value if isinstance(value, str) and re.fullmatch(r"[a-z0-9-]{1,24}", value) else "-"


def _need(condition, *, check="invalid", field=None):
    if not condition:
        raise ConfigurationError(check=check, field=field)


def _object(pairs):
    value = {}
    for key, item in pairs:
        _need(key not in value)
        value[key] = item
    return value


def _json(raw):
    def invalid(_):
        raise ConfigurationError()
    check_private_json_depth(raw)
    value = json.loads(raw, object_pairs_hook=_object, parse_constant=invalid)
    # Also refuse escaped unpaired surrogates, including in unused strings.
    json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return value


def _keys(value, required, optional=()):
    _need(isinstance(value, dict), check="type")
    for key in sorted(required):
        _need(key in value, check="missing", field=key)
    # Unknown keys are private input, so report the containing schema field.
    _need(value.keys() <= set(required) | set(optional))


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def _path(value):
    _need(isinstance(value, str), check="type")
    _need(value and "\0" not in value)
    path = Path(value)
    _need(path.is_absolute() and ".." not in path.parts and str(path) == value)
    _need(path.resolve() == path, check="symlink")
    return path


def _directory(path, *, readonly=False):
    info = path.lstat()
    _need(not stat.S_ISLNK(info.st_mode), check="symlink")
    _need(stat.S_ISDIR(info.st_mode), check="type")
    _need(info.st_uid == os.getuid(), check="owner")
    _need(stat.S_IMODE(info.st_mode) in ((0o500, 0o700) if readonly else (0o700,)), check="mode")
    _need(path.resolve() == path, check="symlink")


def _custody(info, *, readonly=False):
    _need(not stat.S_ISLNK(info.st_mode), check="symlink")
    _need(stat.S_ISREG(info.st_mode), check="type")
    _need(info.st_uid == os.getuid(), check="owner")
    _need(stat.S_IMODE(info.st_mode) in ((0o400, 0o600) if readonly else (0o600,)), check="mode")
    _need(info.st_nlink == 1, check="links")


def _metadata(info, limit, *, readonly=False):
    _custody(info, readonly=readonly)
    _need(0 < info.st_size <= limit, check="size")


@dataclass(frozen=True, repr=False)
class PrivateFile:
    path: Path

    def check(self, *, missing=False, limit=16384, readonly=False):
        _directory(self.path.parent, readonly=readonly)
        try:
            _metadata(self.path.lstat(), limit, readonly=readonly)
        except FileNotFoundError:
            _need(missing, check="missing")

    def read(self, *, missing=False, limit=16384):
        """Service-only read, with a second custody check on the opened inode."""
        self.check(missing=missing, limit=limit)
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            if missing:
                return None
            raise
        with os.fdopen(fd, "rb") as stream:
            _metadata(os.fstat(stream.fileno()), limit)
            raw = stream.read(limit + 1)
        _need(0 < len(raw) <= limit, check="size")
        return raw


def _private_json(path, *, limit=1048576):
    # Read/custody errors remain global refusals. Only the bounded content is
    # local, including an empty/oversized file; never stringify its exception.
    try:
        raw = PrivateFile(path).read(limit=limit)
    except ConfigurationError as error:
        if error.check != "size":
            raise
        raise PrivateStateError() from None
    try:
        return _json(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise PrivateStateError() from None


@dataclass(frozen=True, repr=False)
class Endpoint:
    address: str
    port: int
    tls: bool = False

    @classmethod
    def parse(cls, value, *, ha=False):
        _keys(value, ("address", "port"), ("tls",))
        with _configuration(field="address"):
            address = ipaddress.IPv4Address(value["address"])
            # Numeric local or documentation addresses only; no DNS, public hosts,
            # link-local discovery, multicast, unspecified or subnet broadcasts.
            allowed = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8",
                       "192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")
            _need(isinstance(value["address"], str) and str(address) == value["address"]
                  and any(address in ipaddress.IPv4Network(net) for net in allowed)
                  and address.packed[-1] not in (0, 255))
        _need(_integer(value["port"], 1, 65535), field="port")
        _need(type(value.get("tls", False)) is bool, check="type", field="tls")
        tls = value.get("tls", False)
        _need((ha and (tls or address.is_loopback)) or (not ha and not tls), field="tls")
        return cls(str(address), value["port"], tls)

    def origin(self):
        return f"{'https' if self.tls else 'http'}://{self.address}:{self.port}"


@dataclass(frozen=True, repr=False)
class RuntimeLight:
    public: LightConfig
    endpoint: Endpoint | None
    credential: PrivateFile | None
    options: dict = field(repr=False)
    ha_binding: object = field(default=None, repr=False)
    ha_user: str | None = field(default=None, repr=False)
    routes: tuple = field(default=(), repr=False)


@dataclass(frozen=True, repr=False)
class RuntimeRoute:
    route: str
    endpoint: Endpoint | None
    credential: PrivateFile | None
    ha_binding: object = None
    ha_user: str | None = None
    ha_profile: str | None = None


@dataclass(frozen=True, repr=False)
class Configuration:
    lights: tuple[RuntimeLight, ...]
    state_dir: Path


def _controller_owner(kind, endpoint):
    return kind + "-" + revision(asdict(endpoint))


@_configuration("route", field="route")
def _route(value, adapter, entities, endpoints):
    _keys(value, ("route",), ("endpoint", "credential_file", "ha"))
    mode = value["route"]
    _need(mode in ("direct", "ha"))
    with _configuration(field="endpoint"):
        endpoint = Endpoint.parse(value["endpoint"], ha=mode == "ha") if "endpoint" in value else None
    if endpoint is None and adapter.adapter == "pendant" and mode == "direct":
        endpoint = Endpoint("127.0.0.1", 1883)
    _need(adapter.listed_only or endpoint is not None, check="missing", field="endpoint")
    if endpoint and mode == "direct" and not adapter.listed_only:
        peer = (endpoint.address, endpoint.port)
        _need(peer not in endpoints or adapter.adapter == endpoints[peer] == "hue", field="endpoint")
        endpoints[peer] = adapter.adapter
    with _configuration("credential", field="credential_file"):
        credential = PrivateFile(_path(value["credential_file"])) if "credential_file" in value else None
        _need(credential is None or adapter.adapter != "wled" or mode == "ha")
        if credential and not adapter.listed_only:
            credential.check(missing=True, readonly=mode == "ha")
    binding, user, profile_name = None, None, None
    if "ha" in value:
        from .adapters.home_assistant import HABinding
        from .adapters.ha_profiles import reviewed_profile
        ha = value["ha"]
        with _configuration(field="ha"):
            _keys(ha, ("entities", "reviewed", "profile", "user"))
        _need(isinstance(ha["entities"], list) and isinstance(ha["profile"], str)
              and 1 <= len(ha["profile"]) <= 128 and type(ha["reviewed"]) is bool, field="ha")
        _need(isinstance(ha["user"], str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", ha["user"]), field="user")
        user, profile_name = ha["user"], ha["profile"]
        with _configuration(field="ha"):
            binding = HABinding(tuple(ha["entities"]), reviewed=ha["reviewed"],
                                profile=reviewed_profile(profile_name))
        _need(binding.entities and (adapter.adapter != "pendant" or len(binding.entities) == 2)
              and not entities.intersection(binding.entities), field="entities")
        entities.update(binding.entities)
    _need((mode == "ha") == (binding is not None))
    return RuntimeRoute(mode, endpoint, credential, binding, user, profile_name)


@_configuration("option", field="options")
def _pendant_options(options):
    if "pendant_topics" in options:
        topics = options["pendant_topics"]
        _need(isinstance(topics, list) and len(topics) == 2
              and all(isinstance(t, str) and 1 <= len(t.encode()) <= 512
                      and not any(c in t for c in ("+", "#", "\0"))
                      and all(t.split("/")) for t in topics)
              and topics[0] != topics[1]
              and not any(a.startswith(b + "/") for a, b in (topics, topics[::-1])), field="pendant_topics")
    if "pendant_recovery_file" in options:
        with _configuration(field="pendant_recovery_file"):
            PrivateFile(_path(options["pendant_recovery_file"])).check(limit=1048576)
    if "pendant_recovery_profile" in options:
        _pendant_profile(options["pendant_recovery_profile"])


@_configuration("option", field="pendant_recovery_profile")
def _pendant_profile(profile):
    numbers = ("broker_queue", "admission_queue", "attempt_timeout", "retry_backoff", "deferred", "device_allowance",
               "report_delay", "hue_tolerance", "saturation_tolerance")
    integers = ("brightness_tolerance", "mired_tolerance")
    required = ("version", "attempts", "get_device_reads", "colour_preserves_power") + numbers + integers
    _keys(profile, required, ("optimistic", "cache_state"))
    _need(profile["version"] == "z2m-direct-v1" and _integer(profile["attempts"], 1, 10)
          and profile["get_device_reads"] is True and profile["colour_preserves_power"] is True
          and profile.get("optimistic", False) is False and profile.get("cache_state", False) is False)
    for key in numbers:
        high = 60 if key == "report_delay" else 5 if key.endswith("tolerance") else 3600
        v = profile[key]
        _need(type(v) in (int, float) and math.isfinite(v) and 0 <= v <= high)
    _need(profile["attempt_timeout"] > 0 and profile["device_allowance"] >= 5
          and all(_integer(profile[k], 0, 5) for k in integers))


@_configuration("option", field="options")
def _hue_options(options):
    keys = {"bridge_id", "bridge_mac", "recovery_directory"}
    if not (keys | {"binding"}).intersection(options):
        return
    _keys(options, keys, ("binding",))
    _need(isinstance(options["bridge_id"], str)
          and re.fullmatch(r"[0-9a-f]{16}", options["bridge_id"]), field="bridge_id")
    _need(isinstance(options["bridge_mac"], str)
          and re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", options["bridge_mac"]), field="bridge_mac")
    compact = options["bridge_mac"].replace(":", "")
    _need(options["bridge_id"] == compact[:6] + "fffe" + compact[6:], field="bridge_id")
    with _configuration(field="recovery_directory"):
        _directory(_path(options["recovery_directory"]))
    if "binding" in options:
        _hue_binding(options["binding"])


@_configuration("option", field="binding")
def _hue_binding(binding):
    from .adapters.hue import HueBinding, HueElement
    _keys(binding, ("area", "elements", "channels", "strip_order"))
    _need(all(isinstance(binding[k], list) for k in ("elements", "channels", "strip_order")))
    for element in binding["elements"]:
        _keys(element, ("id", "name", "kind", "path_role", "service", "light", "device"))
    return HueBinding(binding["area"], tuple(HueElement(**e) for e in binding["elements"]),
               tuple(tuple(c) for c in binding["channels"]), tuple(binding["strip_order"]))


@_configuration("env", light="-", field=SWITCH)
def load_config(environ=None):
    """Validate the entire private inventory before construction or state writes.

    This function never reads credential material. Missing authority is a route
    state; unsafe existing authority is a configuration refusal.
    """
    source = os.environ if environ is None else environ
    try:
        _need(enabled(source))
        with _configuration(field=STATE):
            state_value = source[STATE]
        with _configuration("state-dir", field=STATE):
            state = _path(state_value)
            _directory(state)
            # V2 and v3 storage must never share a directory.
            _need(state != Path(source.get("FARBSPIEL_STATE_DIRECTORY", "/var/lib/farbspiel")))
        with _configuration(field=CONFIG):
            config_value = source[CONFIG]
        with _configuration("config-file", field=CONFIG):
            config_file = PrivateFile(_path(config_value))
            raw = config_file.read(limit=MAX_CONFIG_BYTES)
        with _configuration("config-json", field="lights"):
            value = _json(raw)
            _keys(value, ("lights",))
            _need(isinstance(value["lights"], list), check="type")
            _need(1 <= len(value["lights"]) <= 16, check="size")
        lights, endpoints, entities = [], {}, set()
        for row in value["lights"]:
            with _configuration("light", light=_public_light_id(row), field="light"):
                _keys(row, ("id", "name", "kind", "route", "devices", "physical_outputs", "listed_only"),
                      ("endpoint", "credential_file", "house_enabled", "options", "ha", "routes"))
                _need(isinstance(row["kind"], str) and row["kind"] in KINDS, field="kind")
                _need(row["route"] in ("direct", "ha"), field="route")
                for flag in ("listed_only", "house_enabled"):
                    _need(type(row.get(flag, False)) is bool, check="type", field=flag)
                with _configuration(field="id"):
                    adapter = AdapterConfig(row["id"], row["kind"],
                        "home-assistant" if row["route"] == "ha" else "direct",
                        listed_only=row["listed_only"], house_enabled=row.get("house_enabled", False),
                        credential_owner=row["id"])
                    _need((row["kind"] == "pendant") == (adapter.light == "pendant"))
                _need(valid_text(row["name"], scalar_limit=64), field="name")
                _need(isinstance(row["devices"], list), check="type", field="devices")
                _need(isinstance(row["physical_outputs"], list), check="type", field="physical_outputs")
                with _configuration(field="physical_outputs"):
                    outputs = row["physical_outputs"]
                    _need(outputs and len(set(outputs)) == len(outputs)
                          and all(isinstance(output, str) and output for output in outputs))
                refs = []
                for ref in row["devices"]:
                    _need(isinstance(ref, dict) and len(ref) == 1
                          and all(isinstance(k, str) and isinstance(v, str) for k, v in ref.items()), field="devices")
                    refs.append(DeviceRef(*next(iter(ref.items()))))
                public = LightConfig(adapter, row["name"], KINDS[row["kind"]], tuple(refs),
                                     tuple(row["physical_outputs"]))
                with _configuration(field="devices"):
                    public.validate()
                route_values = row.get("routes")
                if route_values is None:
                    _need("routes" not in row, field="routes")
                    route_values = [{k: row[k] for k in ("route", "endpoint", "credential_file", "ha") if k in row}]
                else:
                    _need(not set(row) & {"endpoint", "credential_file", "ha"}
                          and isinstance(route_values, list) and 1 <= len(route_values) <= 2, field="routes")
                    order = [r.get("route") if isinstance(r, dict) else None for r in route_values]
                    _need(order in (["direct"], ["ha"], ["direct", "ha"]), field="routes")
                routes = tuple(_route(r, adapter, entities, endpoints) for r in route_values)
                selected = next((r for r in routes if r.route == row["route"]), None)
                _need(selected is not None, field="route")
                if adapter.adapter == "hue":
                    bridge = next((r for r in routes if r.route == "direct"), None)
                    if bridge and bridge.endpoint:
                        public = replace(public, adapter=replace(adapter,
                            credential_owner=_controller_owner("hue", bridge.endpoint)))
                with _configuration("option", field="options"):
                    options = row.get("options", {})
                    _keys(options, (), ("segments", "panels", "verified_canvas", "orientation_confirmed",
                                        "pendant_topics", "pendant_recovery_file", "pendant_recovery_profile",
                                        "bridge_id", "bridge_mac", "binding", "recovery_directory"))
                    for flag in ("verified_canvas", "orientation_confirmed"):
                        _need(type(options.get(flag, False)) is bool, check="type", field=flag)
                    for key, kind, high in (("segments", "wled", 255), ("panels", "nanoleaf", 65535)):
                        if key in options:
                            ids = options[key]
                            _need(adapter.adapter == kind and isinstance(ids, list) and 1 <= len(ids) <= 256
                                  and all(_integer(i, 0, high) for i in ids) and len(set(ids)) == len(ids), field=key)
                    _need(not set(options) & {"verified_canvas", "orientation_confirmed"}
                          or adapter.adapter == "nanoleaf")
                    pendant_keys = {"pendant_topics", "pendant_recovery_file", "pendant_recovery_profile"}
                    _need(not set(options) & pendant_keys or adapter.adapter == "pendant")
                    hue_keys = {"bridge_id", "bridge_mac", "binding", "recovery_directory"}
                    _need(not set(options) & hue_keys or adapter.adapter == "hue")
                    _pendant_options(options)
                    _hue_options(options)
                    if adapter.adapter == "hue" and options:
                        _need(public.devices[0].value == options["bridge_mac"], field="bridge_mac")
                lights.append(RuntimeLight(public, selected.endpoint, selected.credential, deepcopy(options),
                                           selected.ha_binding, selected.ha_user, routes))
        # A bridge has one authority source, regardless of which area happens
        # to request custody first. Omitted sources share the configured one.
        sources, bridges, identities, members = {}, {}, {}, set()
        for light in lights:
            with _configuration("option", light=light.public.adapter.light, field="binding"):
                if light.public.adapter.adapter == "hue":
                    for route in light.routes:
                        if route.route == "direct" and route.credential:
                            owner = light.public.adapter.credential_owner
                            _need(owner not in sources or sources[owner] == route.credential,
                                  field="credential_file")
                            sources[owner] = route.credential
                    if light.options:
                        owner = light.public.adapter.credential_owner
                        identity = (light.options["bridge_id"].lower(), light.options["bridge_mac"])
                        specification = identity + (light.options["recovery_directory"],)
                        _need(owner not in bridges or bridges[owner] == specification)
                        _need(identity[0] not in identities or identities[identity[0]] == owner)
                        outputs = {(identity[0], e["light"]) for e in light.options.get("binding", {}).get("elements", [])}
                        _need(not members.intersection(outputs))
                        members.update(outputs)
                        bridges[owner], identities[identity[0]] = specification, owner
        # Reuse the public ownership/cardinality validator without constructing
        # a drivable adapter. No light is activated on a partial inventory.
        with _configuration("light", field="lights"):
            LightRegistry(tuple(light.public for light in lights), lambda c: InertAdapter(c))
        return Configuration(tuple(lights), state)
    except ConfigurationError:
        raise
    except Exception:
        raise ConfigurationError() from None


def _atomic(path, value, *, deadline=None, mono=time.monotonic, current=lambda: True):
    """Private same-directory replacement; failed scratch is always removed."""
    _directory(path.parent)
    if path.exists() or path.is_symlink():
        PrivateFile(path).check(limit=1048576)
    raw = value if isinstance(value, bytes) else json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    _need(0 < len(raw) <= 1048576)
    fd, temporary = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        if not current() or deadline is not None and mono() >= deadline:
            raise AdapterError("deadline-exceeded")
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        # Includes fsync/replace/fence failures; committed files have no scratch.
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _sweep_pending(directory):
    """Only our safe scratch files, only after acquiring the service lock."""
    _directory(directory)
    for child in directory.iterdir():
        info = child.lstat()
        if child.name.startswith(".pending-"):
            _need(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                  and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1)
            child.unlink()
        elif stat.S_ISDIR(info.st_mode):
            _sweep_pending(child)


class Journal:
    """Cached, locked recovery storage; missing existing records fail closed.

    A fresh null record means no command has ever been dispatched. Each adapter
    durably replaces it with its own pre-send ledger before any transmission.
    """
    def __init__(self, path, *, fresh=False, initial=None, default_context=None, on_reject=None):
        self.path, self._mutex, self._fd = path, threading.Lock(), None
        self._save_gate = threading.Lock()
        self._default_context = default_context
        self._on_reject, self._rejected = on_reject, False
        _directory(path.parent)
        lock = path.with_suffix(".lock")
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            _need(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                  and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if fresh:
                _need(not path.exists() and not path.is_symlink())
                _atomic(path, initial)
            try:
                self._value = _private_json(path)
            except PrivateStateError:
                if on_reject is None:
                    raise
                self._value = None
                self.reject()
            self._fd = fd
        except Exception:
            os.close(fd)
            raise

    def reject(self):
        # Owning parsers call this for a schema/binding mismatch as well. Keep
        # their quarantine, but never let recovery overwrite rejected evidence.
        if not self._rejected:
            self._rejected = True
            if self._on_reject is not None:
                self._on_reject()

    def rejected(self):
        return self._rejected

    def note_failure(self, reason):
        if self._on_reject is not None:
            self._on_reject(reason)

    def load(self):
        with self._mutex:
            if self._rejected:
                raise PrivateStateError()
            return deepcopy(self._value)

    def save(self, value, *, deadline=None, mono=None, is_current=lambda: True):
        if self._rejected:
            raise AdapterError("ambiguous-command")
        if self._default_context is not None:
            inherited_deadline, inherited_mono = self._default_context()
            if deadline is None:
                deadline = inherited_deadline
            if mono is None:
                mono = inherited_mono
        mono = mono or time.monotonic
        acquired = (self._save_gate.acquire() if deadline is None else
                    self._save_gate.acquire(timeout=max(0, deadline - mono())))
        if not acquired:
            raise AdapterError("deadline-exceeded")
        def persist():
            try:
                with self._mutex:
                    if self._fd is None:
                        raise AdapterError("ambiguous-command")
                _atomic(self.path, value, deadline=deadline, mono=mono, current=is_current)
                with self._mutex:
                    self._value = deepcopy(value)
            finally:
                self._save_gate.release()
        if deadline is None:
            persist()
            return True
        # WLED passes the original request deadline. One retained save per
        # journal may finish late, conservatively marking work as pending;
        # another save cannot overtake it. No snapshot lock waits on disk.
        done, failed = threading.Event(), []
        def bounded():
            try:
                persist()
            except Exception:
                failed.append(True)
            finally:
                done.set()
        try:
            threading.Thread(target=bounded, name="lightycon-v3-journal", daemon=True).start()
        except Exception:
            self._save_gate.release()
            raise AdapterError("ambiguous-command") from None
        if not done.wait(max(0, deadline - mono())) or failed or mono() >= deadline:
            raise AdapterError("deadline-exceeded")
        return True

    def close(self):
        with self._save_gate:
            with self._mutex:
                if self._fd is not None:
                    os.close(self._fd)
                    self._fd = None


class CredentialCustody:
    """Service-only authority loading and button-job persistence, never logging."""
    def __init__(self, source, destination, owner, clock, *, format=None):
        self.source, self.destination, self.owner, self.clock = source, destination, owner, clock
        self.format = format
        self._lock = threading.Lock()

    def _material(self, material):
        _need(isinstance(material, bytes) and 1 <= len(material) <= 16384)
        if self.format == "hue":
            value = _json(material)
            _keys(value, ("application_key", "client_key"))
            _need(isinstance(value["application_key"], str)
                  and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value["application_key"])
                  and isinstance(value["client_key"], str)
                  and re.fullmatch(r"[0-9a-fA-F]{32}", value["client_key"]))
            material = json.dumps(value, separators=(",", ":")).encode("ascii")
        else:
            material = material.rstrip(b"\r\n")
        _need(1 <= len(material) <= 16384 and all(32 < c < 127 for c in material))
        return material

    def load(self):
        # A concurrent durable save may be slow. Refuse this passive read
        # immediately rather than exposing its candidate or waiting past a
        # transport receipt's budget. Status projections never call load().
        if not self._lock.acquire(blocking=False):
            raise AdapterError("device-unreachable")
        try:
            source = (PrivateFile(self.destination) if self.destination.exists() or self.destination.is_symlink()
                      else self.source or PrivateFile(self.destination))
            material = source.read(missing=True)
            if material is not None:
                material = self._material(material)
            return material
        except Exception:
            raise AdapterError("not-paired") from None
        finally:
            self._lock.release()

    def __call__(self, owner, material, *, deadline, is_current):
        try:
            _need(owner == self.owner)
            material = self._material(material)
            with self._lock:
                previous = PrivateFile(self.destination).read(missing=True)
                try:
                    _atomic(self.destination, material, deadline=deadline, mono=lambda: self.clock().mono,
                            current=is_current)
                    if is_current() is not True or self.clock().mono >= deadline:
                        raise AdapterError("deadline-exceeded")
                except Exception:
                    # A directory-fsync failure or late completion can occur
                    # AFTER replace. Never let a passive read/restart validate
                    # that refused candidate. Readers share this custody lock.
                    restored = False
                    if previous is not None:
                        try:
                            _atomic(self.destination, previous)
                            restored = True
                        except Exception:
                            # Replace may have restored the old key before a
                            # later failure. Preserve only those exact bytes.
                            try:
                                restored = PrivateFile(self.destination).read(missing=True) == previous
                                if restored:
                                    directory = os.open(self.destination.parent,
                                                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                                    try:
                                        os.fsync(directory)
                                    finally:
                                        os.close(directory)
                            except Exception:
                                pass
                    if not restored:
                        PrivateFile(self.destination).check(missing=True)
                        self.destination.unlink(missing_ok=True)
                        directory = os.open(self.destination.parent,
                                            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                        try:
                            os.fsync(directory)
                        finally:
                            os.close(directory)
                    raise
            return True
        except Exception:
            LOGGER.warning("v3-pairing-save-failed")
            return False


class InertAdapter:
    """No transport, authority loader, jobs or storage, even for passive reads."""
    verified_direct = False

    def __init__(self, config, *, clock=clock, word="unsupported"):
        self.config, self.clock, self.word, self.generation = config, clock, word, 0

    def observe(self):
        return RouteObservation(supported=False)

    def snapshot(self):
        return AdapterSnapshot(self.observe(), self.generation, None, None)

    def truth(self, *, at=None):
        truth = connection_truth(self.config, self.observe(), at or self.clock())
        if self.config.listed_only:
            return truth
        return ConnectionTruth("needs-secret" if self.word == "needs-secret" else
            "offline" if self.word == "ha-unbound" else "unsupported",
            self.config.adapter == "wled" and self.config.mode == "direct", False, dict(truth.connection, active=None,
                                                        reason=None, blocked=self.word))

    def capabilities(self, *, at=None):
        return Capabilities(False, False, False, False, "none", None)

    def read_layout(self, *, at=None):
        return Layout("unavailable", reason="listed-only") if self.config.listed_only else Layout("unsupported", reason="not-supported")

    def read_effects(self, *, at=None):
        return Effects("unavailable", reason="listed-only") if self.config.listed_only else Effects("unsupported", reason="not-supported")

    def read_frame(self):
        if self.config.adapter == "pendant":
            raise AdapterError("unsupported")
        return dict(contract_version=3, light=self.config.light, frame=None)

    def effect_list_valid(self, *, at):
        return False

    def pairing_status(self):
        return False

    def connection_refusal(self, *, mode, fallback):
        return "listed-only" if self.config.listed_only else "ha-unbound" if mode == "home-assistant" or fallback else self.word

    def _refuse(self, *args, **kwargs):
        return DispatchResult("not-sent", error="listed-only" if self.config.listed_only else self.word)

    configure_connection = refresh = reconcile = apply_colours = play_effect = set_power = pairing_start = publish_frame = _refuse

    def cancel(self):
        if self.config.listed_only:
            return self._refuse()
        self.generation += 1
        return DispatchResult("accepted", cancelled=True)

    def clear_frame(self):
        return self._refuse() if self.config.listed_only else DispatchResult("accepted")

    def close(self):
        pass


def factory_catalogue(producer, at):
    """Read factory DATA; keep the existing shared curve for evaluation."""
    result = []
    for item in producer.catalogue(at):
        value = deepcopy(item)
        value.pop("targets", None)
        # V3's intentional precision amendment, without changing frozen v2 data.
        for colour in value["colours"]:
            if "position" in colour:
                colour["position"] = float(Decimal(str(colour["position"])).quantize(
                    Decimal("0.0001"), rounding=ROUND_HALF_EVEN))
        result.append(value)
    return result


class BindingMismatch(Exception):
    """Retained recovery belongs to a different physical binding."""


@dataclass(repr=False)
class ControllerResources:
    """One authority and button job per physical controller, never per area.

    Owning modules serialize access to pairing_job with lock, retaining the
    original job/deadline across every area's repeated pairing presses.
    """
    owner: str
    custody: CredentialCustody
    pairing_job: object = None
    lock: object = field(default_factory=threading.RLock)


class SharedConnections:
    """Service-owned physical-controller resources, shared across logical areas."""
    def __init__(self):
        self._lock, self._values, self._controllers = threading.Lock(), {}, {}

    @staticmethod
    def _key(kind, endpoint):
        return (kind, endpoint.address, endpoint.port, endpoint.tls)

    def get(self, kind, endpoint, create):
        key = self._key(kind, endpoint)
        with self._lock:
            if key not in self._values:
                self._values[key] = create()
            return self._values[key]

    def controller(self, kind, endpoint, create):
        key = self._key(kind, endpoint)
        with self._lock:
            if key not in self._controllers:
                self._controllers[key] = create()
            return self._controllers[key]


@dataclass(frozen=True, repr=False)
class ConstructionContext:
    """Private owning-module seam. Never represent authority or private rows."""
    row: RuntimeLight
    clock: object
    state_dir: Path
    connections: SharedConnections
    register_close: object
    on_foreign: object
    _factory: object

    def directory(self):
        return self._factory.directory(self.row)[0]

    def note_private(self, reason):
        self._factory.note_private(self.row, reason)

    def journal(self, *, initial=None, name="recovery"):
        return self._factory.journal(self.row, initial=initial, name=name)

    def custody(self):
        if self.row.public.adapter.adapter == "hue":
            return self.controller().custody
        self._factory.directory(self.row)
        directory = self.state_dir / "credentials"
        directory.mkdir(mode=0o700, exist_ok=True)
        _directory(directory)
        return CredentialCustody(self.row.credential, directory / "authority",
                                 self.row.public.adapter.light, self.clock)

    def controller(self):
        return self._factory.controller(self.row)

    def route_adapter(self, route):
        return self._factory.route_adapter(self.row, route)

    def private_file(self, path):
        source = PrivateFile(_path(str(path)))
        source.check()
        return source

    def set_on_foreign(self, adapter):
        adapter.set_on_foreign(self.on_foreign)


class HueJobs:
    """One event reader per bridge; pairing retains the bridge's original job.

    These are the owning module's scheduler methods, not command receipts.
    The bridge bounds its event socket reads and pairing network/storage work.
    """
    def __init__(self, bridge):
        self.bridge, self.stop = bridge, threading.Event()
        self.thread = None
        self.log_after = 0
        self.guard_due, self.guard_lock = 0, threading.Lock()
        self.lock, self.connection = threading.Lock(), None
        transport = bridge._transport
        self.original_connection = transport._connection
        def connection(timeout):
            if threading.current_thread() is self.thread and self.stop.is_set():
                raise AdapterError("deadline-exceeded")
            opened = self.original_connection(timeout)
            if threading.current_thread() is self.thread:
                with self.lock:
                    self.connection = opened
            return opened
        # Retain the owning transport/parser and every write classification.
        # Track only this dedicated reader's connection for shutdown. Its
        # reviewed _request_abort wakes a blocked TLS read with SHUT_RD.
        transport._connection = connection

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, name="lightycon-hue-events", daemon=True)
            self.thread.start()

    def guard(self, context):
        if not self.guard_lock.acquire(blocking=False):
            return False
        try:
            now = self.bridge.clock().mono
            if now < self.guard_due:
                return False
            self.guard_due = now + 1
            try:
                self.bridge._read_areas(context.deadline, fence=context.is_current)
                self.bridge.finish_releases(context.deadline)
            finally:
                for adapter in self.bridge._adapters:
                    self.bridge._notify_cancellation(adapter)
            return True
        finally:
            self.guard_lock.release()

    def _run(self):
        while not self.stop.is_set():
            try:
                self.bridge.pump_events(limit=1)
            except Exception:
                now = time.monotonic()
                if now >= self.log_after:
                    LOGGER.warning("v3-scheduler-error light=- surface=events error=internal")
                    self.log_after = now + 60
            self.stop.wait(.1)

    def close(self):
        self.stop.set()
        if self.thread is not None:
            expires = time.monotonic() + 5
            while self.thread.is_alive() and time.monotonic() < expires:
                with self.lock:
                    connection = self.connection
                if connection is not None:
                    connection._request_abort()
                self.thread.join(.02)
            if self.thread.is_alive():
                raise AdapterError("deadline-exceeded")
        self.bridge._transport._connection = self.original_connection


class AdapterFactory:
    """Registry of private constructors. Listed-only bypasses every constructor."""
    def __init__(self, runtime, *, accept_first_panels=True):
        self.accept_first_panels = accept_first_panels
        self.runtime, self.builders = runtime, {"wled": self.wled, "nanoleaf": self.nanoleaf,
                                               "ha": self.ha}
        self.route_adapters = {}
        self.private_notes = set()
        # Optional modules are admitted only when they supply the common private
        # builder seam. No guessed constructor arguments or memory substitution.
        for kind, module in OPTIONAL_ADAPTERS.items():
            name = __package__ + ".adapters." + module
            try:
                imported = importlib.import_module(name)
            except ModuleNotFoundError as error:
                if error.name != name:
                    raise
                continue
            builder = getattr(imported, "build_runtime_adapter", None)
            if callable(builder):
                def optional(row, builder=builder, kind=kind):
                    # State is reserved lazily by the helpers. A bare adapter
                    # refusal must not create a light's recovery directory.
                    context = ConstructionContext(row, runtime.clock,
                        runtime.config.state_dir / "lights" / row.public.adapter.light,
                        runtime.connections, runtime.resources.append,
                        lambda generation=None: runtime.foreign(row.public.adapter.light,
                                                               adapter_generation=generation), self)
                    # Owning modules expose either the construction context or
                    # the stricter row + explicit wiring seam. Bind before the
                    # call: a TypeError inside a builder must never retry it.
                    signature = inspect.signature(builder)
                    try:
                        signature.bind(row, clock=runtime.clock, on_foreign=context.on_foreign)
                    except TypeError:
                        strict = False
                    else:
                        strict = True
                    if kind == "hue" and row.options:
                        controller = context.controller()
                        custody = controller.custody
                        if not custody.destination.exists() and custody.source is not None:
                            material = custody.load()
                            if material is not None:
                                _need(custody(controller.owner, material, deadline=runtime.clock().mono + 3,
                                              is_current=lambda: not runtime.closing))
                        # The actual seam keys the bridge by this shared path,
                        # endpoint, identity and recovery directory, never area.
                        context = replace(context, row=replace(row, credential=PrivateFile(custody.destination)))
                    result = (builder(context.row, clock=runtime.clock, on_foreign=context.on_foreign)
                              if strict else builder(context))
                    try:
                        _need(callable(getattr(result, "set_on_foreign", None))
                              and callable(getattr(result, "close", None))
                              and getattr(result, "clock", None) is context.clock)
                        tick = getattr(result, "tick", None)
                        if kind == "pendant" or tick is not None:
                            _need(callable(tick))
                            inspect.signature(tick).bind(context=DispatchContext(0, lambda: False))
                        if kind == "pendant":
                            native = (("apply_step", (None, 0), dict(programs={}, context=None)),
                                      ("pendant_snapshot", (), {}),
                                      ("correct_bare_on", ("up",), dict(context=None)),
                                      ("acknowledge_foreign_detection", (0,), {}))
                            for name, args, kwargs in native:
                                method = getattr(result, name, None)
                                _need(callable(method))
                                inspect.signature(method).bind(*args, **kwargs)
                            notify = getattr(result, "set_on_foreign_summary", None)
                            _need(callable(notify))
                            inspect.signature(notify).bind(runtime.pendant_foreign_summary)
                            notify(runtime.pendant_foreign_summary)
                        _need(callable(getattr(result, "refresh", None)))
                        context.set_on_foreign(result)
                        self.directory(row)
                        if kind == "hue" and row.options:
                            # The seam owns bridge creation. Complete its
                            # documented constructor store hook before any job
                            # can mint authority, always with one custody owner.
                            result.bridge._store = context.controller().custody
                            owner = row.public.adapter.credential_owner
                            if owner not in runtime.hue_jobs:
                                runtime.hue_jobs[owner] = HueJobs(result.bridge)
                    except (ConfigurationError, PrivateStateError, BindingMismatch):
                        result.close()
                        raise
                    except Exception:
                        close = getattr(result, "close", None)
                        if callable(close):
                            close()
                        return InertAdapter(row.public.adapter, clock=runtime.clock)
                    return result
                self.builders[kind] = optional

    def build(self, row):
        config = row.public.adapter
        with _configuration("runtime-build", light=config.light, field="adapter"):
            if config.listed_only:
                return InertAdapter(config, clock=self.runtime.clock)
            builder = self.builders.get("ha" if config.mode == "home-assistant" else config.adapter)
            if builder is None:
                return InertAdapter(config, clock=self.runtime.clock)
            try:
                self.check_other_routes(row)
                adapter = builder(row)
            except BindingMismatch:
                # Retain all old evidence; only this light is blocked for review.
                self.note_private(row, "binding-mismatch")
                adapter = InertAdapter(config, clock=self.runtime.clock)
                adapter.private_refused = True
                return adapter
            except PrivateStateError:
                if (config.light, "recovery-unreadable") not in self.private_notes:
                    self.note_private(row, "content-unreadable")
                adapter = InertAdapter(config, clock=self.runtime.clock)
                adapter.private_refused = True
                return adapter
            except AdapterError as error:
                if error.word == "bad-request":
                    raise ConfigurationError(check="adapter-refused") from None
                raise
            _need(config.light != "pendant" or type(adapter) is not InertAdapter, check="adapter-refused")
            self.runtime.adapters.append(adapter)
            return adapter

    def note_private(self, row, reason):
        # Labels are code-owned; contents, paths and exception text stay private.
        _need(reason in ("content-unreadable", "binding-mismatch", "recovery-unreadable",
                         "recovery-busy", "recovery-write-failed"))
        key = (row.public.adapter.light, reason)
        if key not in self.private_notes:
            self.private_notes.add(key)
            LOGGER.warning("v3-private-state-refused light=%s reason=%s", *key)

    def check_private_custody(self, row):
        """Preflight only runtime-owned reads whose custody refusal is global.

        Hue's external journals and Sky's state/pin belong to local owning
        readers. Unrelated siblings must never turn those into startup errors.
        """
        def check(path):
            if path.parent.exists() or path.parent.is_symlink():
                _directory(path.parent)
            if path.exists() or path.is_symlink():
                _custody(path.lstat())
        directory = self.runtime.config.state_dir / "lights" / row.public.adapter.light
        if not directory.exists():
            return
        _directory(directory)
        check(directory / "binding.json")
        try:
            stored = _private_json(directory / "binding.json", limit=16384)
        except PrivateStateError:
            stored = None
        else:
            if (self._legacy_route(row, stored) is None
                    and (not isinstance(stored, dict) or stored.get("binding") not in
                         (revision(self._binding(row)), revision(self._binding(row, legacy=True))))):
                # The existing reader stops at a mismatched physical binding.
                # Do not escalate a local refusal by inspecting unused stores.
                return
        config = row.public.adapter
        selected = "ha" if config.mode == "home-assistant" else "direct"
        journals = set()
        legacy = None
        if isinstance(stored, dict):
            names = stored.get("journals")
            if isinstance(names, list):
                journals.update(n for n in names if isinstance(n, str)
                    and re.fullmatch(r"(?:direct|ha)/[a-z][a-z0-9-]{0,31}", n)
                    and not n.startswith(selected + "/"))
            legacy = stored.get("legacy")
        if config.mode == "home-assistant" or config.adapter in ("wled", "nanoleaf"):
            if isinstance(legacy, dict) and legacy.get("route") == selected:
                check(directory / "recovery.json")
                check(directory / "recovery.lock")
            else:
                journals.add(selected + "/recovery")
        if journals:
            routes = directory / "routes"
            if routes.exists() or routes.is_symlink():
                _directory(routes)
        for name in journals:
            path = directory / "routes" / (name + ".json")
            check(path)
            # Only the selected route claims a journal lock.
            if name.startswith(selected + "/"):
                check(path.with_suffix(".lock"))
        if isinstance(legacy, dict) and legacy.get("route") != selected:
            for path in directory.glob("*.json"):
                if path.name != "binding.json":
                    check(path)
        if selected == "direct" and config.adapter == "lametric-sky":
            check(directory / "sky-binding.json")
            check(directory / "sky-runtime.lock")
        if selected == "direct" and config.adapter == "nanoleaf":
            credentials = directory / "credentials"
            if credentials.exists() or credentials.is_symlink():
                _directory(credentials)
            # Authority is read by CredentialCustody.load(), whose refusal is
            # local (not-paired), not a whole-runtime custody precondition.

    def check_other_routes(self, row):
        directory = self.runtime.config.state_dir / "lights" / row.public.adapter.light
        if not directory.exists():
            return
        self.directory(row)
        stored = _private_json(directory / "binding.json", limit=16384)
        selected = "ha" if row.public.adapter.mode == "home-assistant" else "direct"
        paths = [(key.split("/")[0], directory / "routes" / (key + ".json"))
                 for key in stored["journals"] if not key.startswith(selected + "/")]
        if stored["legacy"] is not None and stored["legacy"]["route"] != selected:
            legacy = sorted(p for p in directory.glob("*.json") if p.name != "binding.json")
            # A used legacy binding with no ledger cannot establish retirement.
            if not legacy:
                raise BindingMismatch()
            paths.extend((stored["legacy"]["route"], path) for path in legacy)
        for route, path in paths:
            value = _private_json(path)
            if not self._idle_recovery(row, route, value):
                raise BindingMismatch()

    def _idle_recovery(self, row, route, value):
        if value is None:
            return True  # No command has ever been dispatched.
        if route == "ha":
            from .adapters.ha_recovery import HARecoveryJournal
            class Retained:
                def load(self):
                    return value
                def save(self, value):
                    raise BindingMismatch()  # No migration while inactive.
            journal = HARecoveryJournal(Retained(), value.get("binding") if isinstance(value, dict) else None)
            if journal.failed:
                return False
            state = journal.value
            cleared = state["cleared"]
            return (not state["pending"] and not state["quarantined"] and not state["backoff"]["active"]
                    and (cleared is None or cleared["diagnostic_until_wall"] <= self.runtime.clock().wall))
        if not isinstance(value, dict) or value.get("version") != 2:
            return False
        if row.public.adapter.adapter == "wled":
            return (set(value) == {"version", "binding", "epoch", "sequence", "pending", "commands", "late",
                                   "monitor", "backoff", "incidents", "last_clearance", "intent"}
                    and value["pending"] is None and value["intent"] is None and value["monitor"] == [])
        if row.public.adapter.adapter == "nanoleaf":
            return (set(value) == {"version", "binding", "ordinal", "epoch_number", "process", "closed_through",
                                   "suspicions", "last_suspicion", "events", "clearance", "epoch", "work", "monitor"}
                    and value["epoch"] is None and value["work"] == [] and value["monitor"] is None)
        return False  # An opaque owning-module ledger needs its own recovery.

    def _binding(self, row, *, legacy=False):
        value = dict(kind=row.public.adapter.adapter, devices=[r.public() for r in row.public.devices],
            outputs=sorted(row.public.physical_outputs),
            routes=[dict(route=r.route, endpoint=asdict(r.endpoint) if r.endpoint else None,
                         entities=list(r.ha_binding.entities) if r.ha_binding else None,
                         profile=r.ha_profile, user=r.ha_user) for r in row.routes],
            segments=row.options.get("segments", [0]) if row.public.adapter.adapter == "wled" else None,
            panels=row.options.get("panels", []) if row.public.adapter.adapter == "nanoleaf" else None,
            topics=row.options.get("pendant_topics"))
        for key in ("bridge_id", "bridge_mac", "binding", "recovery_directory", "pendant_recovery_file"):
            if key in row.options:
                value[key] = row.options[key]
        if row.public.adapter.adapter == "hue" and "binding" in value and not legacy:
            value["binding"] = _hue_binding(row.options["binding"]).physical()
        return value

    def _legacy_route(self, row, stored):
        for route in row.routes:
            mode = "home-assistant" if route.route == "ha" else "direct"
            if any(stored == dict(binding=revision(dict(self._binding(row, legacy=legacy), mode=mode)))
                   for legacy in (False, True)):
                return route.route
        return None

    def _first_panels(self, row, stored):
        """Only runtime startup may accept an idle empty-membership binding."""
        from .adapters.nanoleaf import recovery_bindings
        if (not self.accept_first_panels or row.public.adapter.adapter != "nanoleaf"
                or "panels" not in row.options or not isinstance(stored, dict)
                or set(stored) != {"version", "binding", "journals", "legacy"}
                or not _integer(stored["version"], 2, 2) or stored["legacy"] is not None
                or stored["binding"] != revision(dict(self._binding(row), panels=[]))):
            return False
        names = stored["journals"]
        if (not isinstance(names, list)
                or any(not isinstance(n, str) or not re.fullmatch(r"(?:direct|ha)/[a-z][a-z0-9-]{0,31}", n)
                       for n in names) or len(names) != len(set(names))):
            return False
        directory = self.runtime.config.state_dir / "lights" / row.public.adapter.light
        for name in names:
            try:
                value = _private_json(directory / "routes" / (name + ".json"))
            except PrivateStateError:
                return False
            if not self._idle_recovery(row, name.split("/")[0], value):
                return False
            # Match the owning adapter's adoption check before committing the
            # manifest; an idle journal for another config cannot be adopted.
            if (name == "direct/recovery" and value is not None
                    and value["binding"] not in recovery_bindings(row.public.adapter, ())):
                return False
        return True

    def directory(self, row):
        root = self.runtime.config.state_dir / "lights"
        root.mkdir(mode=0o700, exist_ok=True)
        _directory(root)
        directory = root / row.public.adapter.light
        fresh = not directory.exists()
        directory.mkdir(mode=0o700, exist_ok=True)
        _directory(directory)
        # Only physical identity and route bindings invalidate retained recovery.
        # Explicit defaults and commissioning/display changes are equivalent.
        binding = dict(version=2, binding=revision(self._binding(row)), journals=[], legacy=None)
        binding_path = directory / "binding.json"
        if fresh:
            _atomic(binding_path, binding)
        else:
            stored = _private_json(binding_path, limit=16384)
            legacy = self._legacy_route(row, stored)
            if legacy is not None:
                # Preserve the ledger location; normalize an exact old formula
                # to its physical fingerprint. The journal manifest records
                # first use, so losing a used route directory fails closed too.
                mode = "home-assistant" if legacy == "ha" else "direct"
                _atomic(binding_path, dict(binding, legacy=dict(route=legacy,
                    binding=revision(dict(self._binding(row), mode=mode)))))
            elif (not isinstance(stored, dict) or stored.get("binding") not in
                  (binding["binding"], revision(self._binding(row, legacy=True)))):
                # A bridge-only row cannot dispatch output or create a recovery
                # journal. Its first reviewed binding starts fresh, but only
                # when every other physical/route field is unchanged and no
                # prior ledger exists. Bound-to-bound changes still fail closed.
                unbound = self._binding(row)
                unbound.pop("binding", None)
                expected = dict(version=2, binding=revision(unbound), journals=[], legacy=None)
                if (row.public.adapter.adapter == "hue" and "binding" in row.options
                        and stored == expected):
                    _atomic(binding_path, binding)
                elif self._first_panels(row, stored):
                    # Preserve every ledger and authority byte. The owning
                    # adapter adopts its idle empty-membership journal too.
                    _atomic(binding_path, dict(stored, binding=binding["binding"]))
                else:
                    raise BindingMismatch()
            else:
                try:
                    _keys(stored, ("version", "binding", "journals", "legacy"))
                    names = stored["journals"]
                    _need(_integer(stored["version"], 2, 2) and isinstance(names, list)
                          and all(isinstance(n, str) and re.fullmatch(r"(?:direct|ha)/[a-z][a-z0-9-]{0,31}", n)
                                  for n in names) and len(names) == len(set(names)))
                    if stored["legacy"] is not None:
                        _keys(stored["legacy"], ("route", "binding"))
                        _need(self._legacy_route(row, dict(binding=stored["legacy"]["binding"]))
                              == stored["legacy"]["route"] and stored["legacy"]["route"] in ("direct", "ha"))
                except ConfigurationError:
                    raise PrivateStateError() from None
                # Only the exact old formula for CURRENT config may migrate.
                # Keep every ledger and its safety state in its original place.
                migrated = dict(stored, binding=binding["binding"])
                if stored["legacy"] is not None:
                    route = stored["legacy"]["route"]
                    mode = "home-assistant" if route == "ha" else "direct"
                    migrated["legacy"] = dict(route=route, binding=revision(dict(self._binding(row), mode=mode)))
                if migrated != stored:
                    _atomic(binding_path, migrated)
        return directory, fresh

    def journal(self, row, *, initial=None, name="recovery"):
        _need(isinstance(name, str) and name != "binding" and re.fullmatch(r"[a-z][a-z0-9-]{0,31}", name))
        directory, fresh = self.directory(row)
        stored = _private_json(directory / "binding.json", limit=16384)
        route = "ha" if row.public.adapter.mode == "home-assistant" else "direct"
        # A legacy ledger remains in its original location/format. Other
        # routes get their own directory; no rename or reinterpretation.
        if stored["legacy"] is not None and stored["legacy"]["route"] == route:
            fresh = False
        else:
            key = route + "/" + name
            fresh = key not in stored["journals"]
            if fresh:
                retained = directory / "routes" / route / (name + ".json")
                if retained.exists() or retained.is_symlink():
                    _directory(retained.parent)
                    _custody(retained.lstat())
                    # Do not register an unexplained old ledger as a fresh
                    # route: even the manifest must remain unchanged on retry.
                    raise PrivateStateError()
                _atomic(directory / "binding.json", dict(stored, journals=sorted(stored["journals"] + [key])))
            root = directory / "routes"
            root.mkdir(mode=0o700, exist_ok=True)
            _directory(root)
            directory = root / route
            directory.mkdir(mode=0o700, exist_ok=True)
            _directory(directory)
        journal = Journal(directory / (name + ".json"), fresh=fresh, initial=initial,
                          default_context=self.runtime.journal_context,
                          on_reject=lambda reason="recovery-unreadable": self.note_private(row, reason))
        self.runtime.resources.append(journal.close)
        return journal

    def controller(self, row):
        _need(row.public.adapter.adapter == "hue")
        route = next((r for r in row.routes if r.route == "direct"), None)
        _need(route is not None and route.endpoint is not None)
        self.directory(row)  # Refuse changed physical bindings before custody.
        def create():
            owner = _controller_owner("hue", route.endpoint)
            root = self.runtime.config.state_dir / "controllers"
            root.mkdir(mode=0o700, exist_ok=True)
            _directory(root)
            directory = root / owner
            directory.mkdir(mode=0o700, exist_ok=True)
            _directory(directory)
            source = next((r.credential for light in self.runtime.config.lights
                if light.public.adapter.credential_owner == owner for r in light.routes
                if r.route == "direct" and r.credential), None)
            return ControllerResources(owner, CredentialCustody(source, directory / "authority",
                                                               owner, self.runtime.clock, format="hue"))
        return self.runtime.connections.controller("hue", route.endpoint, create)

    def route_adapter(self, row, route):
        _need(route == "ha")
        key = (row.public.adapter.light, route)
        if key not in self.route_adapters:
            selected = next((r for r in row.routes if r.route == route), None)
            config = replace(row.public.adapter, mode="home-assistant")
            if selected is None:
                adapter = InertAdapter(config, clock=self.runtime.clock, word="ha-unbound")
            else:
                projected = replace(row, public=replace(row.public, adapter=config),
                    endpoint=selected.endpoint, credential=selected.credential,
                    ha_binding=selected.ha_binding, ha_user=selected.ha_user)
                try:
                    self.check_other_routes(projected)
                    adapter = self.ha(projected)
                except BindingMismatch:
                    self.note_private(row, "binding-mismatch")
                    adapter = InertAdapter(config, clock=self.runtime.clock)
                except PrivateStateError:
                    self.note_private(row, "content-unreadable")
                    adapter = InertAdapter(config, clock=self.runtime.clock)
            self.route_adapters[key] = adapter
            self.runtime.resources.append(adapter.close)
        return self.route_adapters[key]

    def wled(self, row):
        from .adapters.wled import WledAdapter, WledTransport
        from .adapters.wled_io import WledHttpBinding
        journal = self.journal(row)
        binding = WledHttpBinding(row.endpoint.address, row.endpoint.port,
                                  mono=lambda: self.runtime.clock().mono)
        def close_binding():
            if binding.last_attempt is not None:
                binding.last_attempt.abort()
        self.runtime.resources.append(close_binding)
        transport = WledTransport(binding, clock=self.runtime.clock,
                                  binding_id=row.public.adapter.light)
        return WledAdapter(row.public.adapter, transport=transport,
                           segment_ids=tuple(row.options.get("segments", [0])), journal=journal)

    def nanoleaf(self, row, *, transport_factory=None, wait=time.sleep):
        from .adapters.nanoleaf import NanoleafAdapter, SocketHTTPTransport
        journal = self.journal(row)
        directory = self.directory(row)[0] / "credentials"
        directory.mkdir(mode=0o700, exist_ok=True)
        _directory(directory)
        custody = CredentialCustody(row.credential, directory / "authority", row.public.adapter.light,
                                    self.runtime.clock)
        return NanoleafAdapter(row.public.adapter,
            transport=(transport_factory or SocketHTTPTransport)(row.endpoint.address, row.endpoint.port),
            clock=self.runtime.clock, wait=wait,
            load_credential=custody.load, store=custody, recovery_store=journal,
            reviewed_panels=tuple(row.options.get("panels", ())),
            verified_canvas=row.options.get("verified_canvas", False),
            orientation_confirmed=row.options.get("orientation_confirmed", False),
            passive_allowed=True, end_playback=lambda generation, end: self.runtime.foreign(
                row.public.adapter.light, adapter_generation=generation))

    def ha(self, row, *, transport_factory=None):
        from .adapters.ha_recovery import empty_journal
        from .adapters.home_assistant import (HABudget, HAHTTPTransport, HomeAssistantAdapter,
                                             HomeAssistantClient)
        from .adapters.lametric_sky_ha import LaMetricSkyHAAdapter
        if row.ha_binding is None or not row.ha_binding.bound:
            return InertAdapter(row.public.adapter, clock=self.runtime.clock, word="ha-unbound")
        if row.credential is None:
            return InertAdapter(row.public.adapter, clock=self.runtime.clock, word="needs-secret")
        journal = self.journal(row, initial=empty_journal())
        if self.runtime.ha_budget is None:
            self.runtime.ha_budget = HABudget(clock=self.runtime.clock)
        client = HomeAssistantClient(row.ha_binding,
            (transport_factory or HAHTTPTransport)(token_file=row.credential.path, endpoint=row.endpoint.origin()),
            light=row.public.adapter.light, clock=self.runtime.clock, budget=self.runtime.ha_budget,
            controller=revision([row.endpoint.address, row.endpoint.port]),
            controller_spacing=1 if row.public.adapter.adapter == "lametric-sky" else .5,
            recovery_store=journal, dedicated_user=row.ha_user)
        self.runtime.resources.append(client.close)
        kwargs = dict(clock=self.runtime.clock, on_foreign=lambda: self.runtime.foreign(row.public.adapter.light))
        if row.public.adapter.adapter == "lametric-sky":
            return LaMetricSkyHAAdapter(row.public.adapter, ha=client, **kwargs)
        return HomeAssistantAdapter(row.public.adapter, client, **kwargs)


class Scheduler:
    """Bounded, fair per-light jobs; no controller lock spans adapter I/O.

    Adapters retain physical HTTP/bulk buckets, backoff and one-in-flight gates.
    HA clients share one global budget. There is at most one submitted job per
    worker, no executor backlog and no accumulated observation/frame burst.
    """
    HEALTH_PERIOD = 10

    def __init__(self, runtime, *, workers=4):
        _need(_integer(workers, 1, 4), field="workers")
        self.runtime, self.workers = runtime, workers
        self.executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="lightycon-v3")
        self.pending, self.due, self.last_attempt = {}, {}, {}
        self.retry_after = {}
        self.cursor = 0
        self.ids = tuple(entry.config.adapter.light for entry in runtime.registry
                         if type(entry.adapter) is not InertAdapter)
        self.hue_bridge_only = set()
        if getattr(runtime, "hue_lights", ()):
            from .adapters.hue import HueBridgeOnlyAdapter
            self.hue_bridge_only = {entry.config.adapter.light for entry in runtime.registry
                                    if isinstance(entry.adapter, HueBridgeOnlyAdapter)}
        # Value-free validation cache shared by all bridge-only rows on a bridge.
        self.hue_authority, self.hue_authority_after = {}, {}
        self.stop_event, self.thread = threading.Event(), None
        self.errors = 0
        self.log_after = {}

    def _note(self, lid, code, now, *, surface, error):
        try:
            # Keep the light/code budget even when the surface or error changes:
            # failures must not multiply the once-per-minute diagnostic volume.
            key = (lid, code)
            if now >= self.log_after.get(key, -math.inf):
                self.log_after[key] = now + 60
                light = _public_light_id({"id": lid})
                surface = surface if type(surface) is str and surface in SCHEDULER_SURFACES else "other"
                # Extract inside this guard: malformed AdapterErrors can omit
                # word or expose a property that raises. Exception words also
                # include stale/persistence-failed, beyond dispatch refusals.
                if isinstance(error, AdapterError):
                    error = getattr(error, "word", None)
                error = error if type(error) is str and error in ERROR_STATUS else "other"
                # Only fixed codes, validated public ids and closed words. Never
                # format adapter exceptions, authority, endpoints or responses.
                LOGGER.warning(f"{code} light={light} surface={surface} error={error}")
        except Exception:
            # One bare-code attempt; even a broken logging handler must not
            # escape work() and terminate the scheduler via future.result().
            try:
                LOGGER.warning(code)
            except Exception:
                pass

    def _validate_hue_authority(self, adapter, now):
        bridge = adapter.bridge
        with bridge._lock:
            # Authenticated health or pairing already validated the authority.
            # Steady-state surface choice must never open custody or stat files.
            if bridge.direct_paired or now < self.hue_authority_after.get(bridge, -math.inf):
                return
            self.hue_authority_after[bridge] = now + self.HEALTH_PERIOD
        try:
            metadata = os.lstat(bridge._store.destination)
            signature = (metadata.st_ino, metadata.st_mtime_ns, metadata.st_size,
                         metadata.st_mode, metadata.st_uid)
        except OSError:
            signature = None
        cached = self.hue_authority.get(bridge)
        if cached is not None and cached[0] == signature:
            return
        valid = False
        if signature is not None:
            try:
                # Restart validation shares the request lane with bound areas;
                # a passive read must not steal their non-blocking custody lock.
                with bridge._lane(now + 3):
                    if bridge.direct_paired:
                        return
                    valid = bridge._transport._key() is not None
            except AdapterError:
                return  # retry the changed destination next health period
        self.hue_authority[bridge] = (signature, valid)

    def _surface(self, lid, adapter, now):
        # Nanoleaf.tick owns its six-second current/health and 296-second static
        # polls, plus drain/journal work, all through its shared ControllerLane.
        # Duplicating those reads here would break the polling floor.
        managed = getattr(adapter, "runtime_manages_refresh", False)
        if adapter.__class__.__module__ == "service.adapters.nanoleaf":
            managed = True
        if managed:
            return "tick" if now >= max(self.due.get((lid, "tick"), 0),
                                       self.retry_after.get((lid, "tick"), 0)) else None
        if lid in self.hue_bridge_only:
            # No output membership means no guard, current or static reads.
            # Restart custody validation is cached outside this I/O-free choice.
            paired = adapter.bridge.direct_paired or self.hue_authority.get(adapter.bridge, (None, False))[1]
            candidates = ["health"] if paired else ["pairing"]
            with adapter.bridge._lock:
                if paired and adapter.bridge._job is not None:
                    # A cached local key may have been revoked by the bridge.
                    # Keep an explicit replacement job eligible until polled.
                    candidates.append("pairing")
        else:
            quarantine = adapter.snapshot().quarantine
            candidates = (["reconcile"] if quarantine else []) + ["health", "current", "layout", "effect-list"]
            if callable(getattr(adapter, "tick", None)):
                candidates.insert(0, "tick")
            if callable(getattr(adapter, "refresh_guard", None)):
                candidates.insert(0, "guard")
            if callable(getattr(adapter, "poll_events", None)):
                candidates.append("events")
            if lid in getattr(self.runtime, "hue_lights", ()):
                candidates.append("pairing")
                job = self.runtime.hue_jobs[adapter.config.credential_owner]
                if now >= job.guard_due:
                    candidates.insert(0, "hue-guard")
        eligible = []
        for surface in candidates:
            floor = 5 if surface in ("health", "current", "reconcile") else 0
            if now >= self.due.get((lid, surface), 0) and now - self.last_attempt.get((lid, surface), -math.inf) >= floor:
                # Fair among due surfaces, including slow/failed observations.
                # Retry throttling is separate from success/freshness deadlines.
                if now >= self.retry_after.get((lid, surface), 0):
                    eligible.append(surface)
        return min(eligible, key=lambda s: self.last_attempt.get((lid, s), -math.inf)) if eligible else None

    def work(self, lid):
        adapter = self.runtime.registry.get(lid).adapter
        legacy_tick = adapter.__class__.__module__ == "service.adapters.nanoleaf"
        now = self.runtime.clock().mono
        surface = None
        try:
            if lid in self.hue_bridge_only:
                self._validate_hue_authority(adapter, now)
            surface = self._surface(lid, adapter, now)
            if surface:
                self.last_attempt[(lid, surface)] = now
                self.retry_after[(lid, surface)] = now + 1
                context = DispatchContext(now + 3, lambda: not self.stop_event.is_set())
                # Recovery uses the quarantine epoch, independently of cancelled
                # playback generations and irrespective of ready/running state.
                if surface == "reconcile":
                    quarantine = adapter.snapshot().quarantine
                    result = adapter.reconcile(epoch=quarantine.epoch, context=context) if quarantine else DispatchResult("accepted")
                elif surface == "tick":
                    # Nanoleaf's established tick has no result/context protocol.
                    # New owning modules must return their actual fenced result.
                    result = adapter.tick() if legacy_tick else adapter.tick(context=context)
                elif surface == "guard":
                    result = adapter.refresh_guard(context=context)
                elif surface == "pairing":
                    # poll_pairing owns its FIRST-202 thirty-second job. Its
                    # bool is scheduler progress, never a dispatch receipt.
                    adapter.bridge.poll_pairing()
                    self.due[(lid, surface)] = now + 2
                    result = None
                elif surface == "hue-guard":
                    self.runtime.hue_jobs[adapter.config.credential_owner].guard(context)
                    result = None  # native read progress, not a command receipt
                elif surface == "events":
                    # The HA worker owns the closed, filtered subscription and
                    # its reconnect/initial-snapshot validation. No raw event is
                    # passed to the runtime or used to invent guard freshness.
                    adapter.client.subscribe(deadline=context.deadline)
                    for _ in range(128):
                        if self.runtime.clock().mono >= context.deadline or not context.is_current():
                            break
                        adapter.poll_events(timeout=min(.01, context.deadline - self.runtime.clock().mono))
                        if adapter.client._last_receive_idle or not adapter.client.stream_healthy:
                            break
                    if not adapter.client._last_receive_idle and adapter.client.stream_healthy:
                        # A continuously saturated stream cannot establish safe
                        # ownership. Disconnect and end controller ownership.
                        adapter.client.disconnect()
                        self.runtime.foreign(lid)
                    result = DispatchResult("accepted")
                else:
                    result = adapter.refresh(surface, context=context)
                if not isinstance(result, DispatchResult) and not (result is None and (
                        surface in ("pairing", "hue-guard") or legacy_tick and surface == "tick")):
                    raise AdapterError("internal")
                if result is not None and result.error is not None:
                    self._note(lid, "v3-scheduler-refused", now, surface=surface, error=result.error)
                if result is None or result.error != "deadline-exceeded":
                    period = 2 if surface == "pairing" else 1 if surface in ("guard", "hue-guard", "tick", "events") else 5 if surface == "reconcile" else 300 if surface in ("layout", "effect-list") else self.HEALTH_PERIOD
                    self.due[(lid, surface)] = now + period
            self.runtime.inspect(lid)
            if not self.stop_event.is_set():
                self.runtime.paint(lid)
        except Exception as error:
            # Never include exceptions, endpoints or response bodies in logs.
            self.errors = min(self.errors + 1, 1000000)
            self._note(lid, "v3-scheduler-error", now, surface=surface,
                       error=error if isinstance(error, AdapterError) else "internal")
            self.due[(lid, surface)] = now + 5
        finally:
            self.runtime.process_events()

    def step(self):
        self.runtime.process_events()
        for lid, future in tuple(self.pending.items()):
            if future.done():
                future.result()
                self.pending.pop(lid)
        if self.stop_event.is_set() or not self.ids:
            return
        for _ in self.ids:
            if len(self.pending) >= self.workers:
                break
            lid = self.ids[self.cursor % len(self.ids)]
            self.cursor += 1
            if lid not in self.pending:
                self.pending[lid] = self.executor.submit(self.work, lid)

    def _run(self):
        while not self.stop_event.is_set():
            self.step()
            self.stop_event.wait(.1)

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, name="lightycon-v3-scheduler", daemon=True)
            self.thread.start()

    def close(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join()
        self.executor.shutdown(wait=True, cancel_futures=True)


class RuntimeAPI(api_v3.APIv3):
    def _expire_timers(self, at=None, *, lights=None):
        at = at or self.clock()
        for lid, playback in self.playbacks.items():
            if lights is not None and lid not in lights:
                continue
            if playback["running"] and playback["ends_at"] is not None and at.wall >= playback["ends_at"]:
                look = playback["settings"]["end"]
                prefs = self._playback(lid, at)
                self.clear(lid, at, "timer", look)
                # Local intent only. Persistence callbacks never perform I/O;
                # the engine rechecks generation and guards before this look.
                self.intents[lid] = dict(generation=self.generations[lid], timer_look=look,
                    colour=deepcopy(prefs["favourites"][int(prefs["chosen"]) - 1]["colour"]))

    @contextmanager
    def _acceptance(self, light):
        # A13 final step, under the held (reentrant) api.lock, for the
        # addressed light only: first its foreign ends received before the
        # boundary (Runtime.acceptance; foreign-first, as Runtime.handle), then
        # its timer end if due at the acceptance time captured with that
        # boundary. The same local end processing maintain() performs under
        # this lock: clear() plus a recorded look intent, never a dispatch.
        with super()._acceptance(light) as at:
            self._expire_timers(at, lights=(light,))
            yield at

    def _runtime_capture(self):
        self._expire_timers()
        value = super()._runtime_capture()
        # Controller times stay high resolution internally; durable v3 state
        # uses the same four-decimal timestamp precision as public status.
        # Binary round() disagrees with that decimal projection at some ties.
        for playback in value.values():
            if playback["last_end"] is not None:
                playback["last_end"] = public_times(playback["last_end"])
        return value

    def _library_effects(self, *args, **kwargs):
        # This also runs on transaction shadows, whose playback/intent tables
        # are detached. A due timer wins over a library selection repair.
        self._expire_timers()
        return super()._library_effects(*args, **kwargs)

    def _playback(self, light, at):
        value = super()._playback(light, at)
        adapter = self.registry.get(light).adapter
        if light == "pendant" and callable(getattr(adapter, "pendant_snapshot", None)):
            observed = adapter.pendant_snapshot()
            value.update(lamps=deepcopy(observed["lamps"]), mqtt=observed["mqtt"])
            # A private library plan may clear the controller's receipt before
            # its adapter-local cancellation is published. Do not resurrect
            # that old receipt in the candidate projection.
            value["now"]["sent"] = deepcopy(observed["sent"]) if value["now"]["sent"] is not None else None
        return value


class LibraryPreview:
    """Read-only startup projection, without rebinding the durable writer."""
    maintenance_enabled = False
    repair_pending = False

    def __init__(self, library):
        self.library = library

    def __getattr__(self, name):
        return getattr(self.library, name)

    def bind(self, **kwargs):
        pass


@dataclass
class PendantForeign:
    generation: int
    adapter_generation: int
    due: float
    lamps: dict = field(default_factory=dict)
    correct_off: bool = False
    source_epoch: int | None = None
    run_epoch: int | None = None
    source_cancellations: int = 1
    arrived: float | None = None


class Runtime:
    @_configuration("runtime-build", light="-", field="runtime")
    def __init__(self, config, *, producer, library_factory=None, clock=clock,
                 allowed_hosts=None, workers=4):
        # Production requests use the producer's boundary. An explicit host
        # policy must agree with it; omission inherits that single authority.
        allowed_hosts = frozenset(producer.ALLOWED_HOSTS if allowed_hosts is None else allowed_hosts)
        _need(allowed_hosts == frozenset(producer.ALLOWED_HOSTS), check="host-policy", field="allowed_hosts")
        self.config, self.producer, self.clock = config, producer, clock
        self.resources, self.adapters, self.ha_budget, self.events = [], [], None, SimpleQueue()
        self.connections = SharedConnections()
        self.closing, self.closed, self.api = False, False, None
        self.requests, self.active_requests = threading.Condition(), 0
        self.receipt = threading.local()
        self.engine, self.next_frame, self.adapter_generations = {}, {}, {}
        self.owned_generations = {}
        self.pendant_foreign = None
        # A13: arrival_lock is a leaf lock ordering every foreign arrival (both
        # queues) against a final step's boundary. pending_events holds
        # received events a final step left for the ordinary drain, in order.
        # profiled_foreign: profiled-pendant summaries recorded before api.lock
        # is awaited. detections: a pendant summary's arrival generation until
        # its generic notification. boundaries: per light in an open final
        # step, its later arrivals, decided once that Start's outcome is known.
        self.arrival_lock = threading.Lock()
        self.pending_events = deque()
        self.profiled_foreign = deque()
        self.detections, self.detection_local = {}, threading.local()
        self.boundaries = {}
        self.shutdown_errors = 0
        self.hue_jobs, self.hue_lights = {}, set()
        self.scheduler, self.library = None, None
        self.library_durable = False
        configs = tuple(row.public for row in config.lights)
        self.library_factory = library_factory or (lambda state_dir: library_v3.Library(
            library_v3.SnapshotStore(state_dir), lambda at: factory_catalogue(producer, at),
            configs=[c.adapter for c in configs], clock=lambda: clock().wall,
            monotonic=lambda: clock().mono, log=LOGGER.warning))
        try:
            # Single service owner, including different per-light journal sets.
            with _configuration(field="runtime.lock"):
                lock_path = config.state_dir / "runtime.lock"
                fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
                self.resources.append(lambda: os.close(fd))
                info = os.fstat(fd)
                _need(stat.S_ISREG(info.st_mode), check="type", field="runtime.lock")
                _need(info.st_uid == os.getuid(), check="owner", field="runtime.lock")
                _need(stat.S_IMODE(info.st_mode) == 0o600, check="mode", field="runtime.lock")
                _need(info.st_nlink == 1, check="links", field="runtime.lock")
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _sweep_pending(config.state_dir)
            self.library = self.library_factory(config.state_dir)
            self.library_durable = (isinstance(self.library, library_v3.Library)
                                    or getattr(self.library, "durable", False) is True)
            # Reserve wrappers before adapter journals/transports/threads. The
            # projection cannot start maintenance or adopt the writer's lock.
            preview = LightRegistry(configs, lambda c: InertAdapter(c, clock=clock))
            projection = api_v3.APIv3(preview, LibraryPreview(self.library), clock=clock,
                                      allowed_hosts=allowed_hosts, layouts=library_v3.Layouts())
            projection.close()
            factory = AdapterFactory(self)
            for row in config.lights:
                if not row.public.adapter.listed_only:
                    with _configuration(light=row.public.adapter.light, field="adapter"):
                        factory.check_private_custody(row)
            with _configuration(light="pendant", field="adapter"):
                _need(all(row.public.adapter.listed_only or row.public.adapter.adapter != "pendant"
                          or row.public.adapter.mode == "home-assistant" or "pendant" in factory.builders
                          for row in config.lights), check="adapter-refused")
            rows = {row.public.adapter.light: row for row in config.lights}
            self.registry = LightRegistry(configs, lambda c: factory.build(rows[c.light]))
            pendant = self.registry.get("pendant")
            with _configuration(light="pendant", field="adapter"):
                _need(pendant.config.adapter.listed_only or type(pendant.adapter) is not InertAdapter
                      or getattr(pendant.adapter, "private_refused", False),
                      check="adapter-refused")
            self.hue_lights = {entry.config.adapter.light for entry in self.registry
                               if entry.config.adapter.credential_owner in self.hue_jobs}
            self.api = RuntimeAPI(self.registry, self.library, clock=clock, allowed_hosts=allowed_hosts,
                                  layouts=library_v3.Layouts(), read_guard=self.house_guard,
                                  request_boundary=lambda peer, headers: (
                                      producer.allowed_peer(peer) and producer.allowed_request(headers)))
            # A13: already-received foreign ends merge at the final step. The
            # merge re-enters the RLock it is called under and takes only
            # adapter-local locks, the order process_events already uses.
            self.api.acceptance = self.acceptance
            self.adapter_generations = {entry.config.adapter.light: entry.adapter.snapshot().generation
                                        for entry in self.registry}
            self.scheduler = Scheduler(self, workers=workers)
        except ConfigurationError:
            self.close()
            raise
        except Exception:
            self.close()
            raise ConfigurationError() from None

    def start(self):
        for job in self.hue_jobs.values():
            job.start()
        self.scheduler.start()

    def house_guard(self, light, *, at):
        observe = getattr(self.registry.get(light).adapter, "guard_observation", None)
        return observe(at=at) if callable(observe) else None

    def journal_context(self):
        # HA/Nanoleaf's store protocol has no deadline argument. Their calls
        # still run in the receiving controller thread; propagate that original
        # absolute fence, rather than restarting three seconds at the disk call.
        mono = lambda: self.clock().mono
        return getattr(self.receipt, "deadline", mono() + 3), mono

    def foreign(self, light, *, adapter_generation=None):
        if self.api is not None and not self.closing:
            with self.arrival_lock:
                detection = None
                token = getattr(self.detection_local, "token", None) if light == "pendant" else None
                if token is not None and adapter_generation is None:
                    # The generic notification of the pendant detection whose
                    # summary this thread just delivered.
                    self.detection_local.token = None
                    detection = self.detections.pop(token, None)
                if adapter_generation is None and light in self.boundaries:
                    # A13: after an open final step's boundary. An end tagged
                    # with its adapter generation keeps its exact fence above.
                    self.boundaries[light].append((None, detection))
                    return
                self._queue_foreign(light, adapter_generation, detection)

    def _queue_foreign(self, light, adapter_generation, detection=None):
        """Under arrival_lock: queue one end with its generation fence."""
        if detection is not None and detection.get("run_epoch") == self.api.run_epochs[light]:
            # A13: its summary was received before the final step that accepted
            # this run, so it cannot end that run. Any other run: unchanged.
            self.events.put((light, detection["generation"]))
            return
        owned = self.owned_generations.get(light)
        if adapter_generation is not None and (not owned or owned[1] != adapter_generation):
            return
        self.events.put((light, owned[0] if owned else self.api.generations[light]))

    def pendant_foreign_summary(self, summary):
        """Queue no-profile detections without taking the controller lock.

        Paho must keep processing receipts while paint holds api.lock. The
        controller merges immutable events in process_events and resolves the
        correction against the completed handoff. The eligible-profile path
        retains its existing synchronous policy.
        """
        from .adapters.pendant import ForeignSummary, OffReport, StateReport
        if not isinstance(summary, (ForeignSummary, OffReport, StateReport)) or self.api is None or self.closing:
            return
        adapter = self.registry.get("pendant").adapter
        observed = adapter.snapshot().generation if adapter._profile is None else None
        with self.arrival_lock:  # a leaf lock: no adapter or controller lock inside
            if not isinstance(summary, StateReport):
                # A13: a detection (summary, then its generic notification on
                # this thread). Its arrival generation binds that notification
                # only if a final step accepts a run after seeing the summary.
                stale = getattr(self.detection_local, "token", None)
                if stale is not None:
                    self.detections.pop(stale, None)
                token = object()
                self.detections[token] = dict(generation=self.api.generations["pendant"])
                self.detection_local.token = token
            if adapter._profile is None:
                if "pendant" in self.boundaries:
                    self.boundaries["pendant"].append((summary, observed))  # A13: after the boundary
                else:
                    self.events.put(("pendant", self.api.run_epochs["pendant"], summary, observed))
                return
            # A13: record before waiting, so a final step holding the lock
            # applies it first, exactly as this thread then would.
            self.profiled_foreign.append(summary)
        with self.api.lock:
            self._drain_profiled_foreign()

    def _drain_profiled_foreign(self, *, limit=None):
        """Under api.lock: apply recorded profiled detections once, in order.
        While a pendant final step is open, only that step drains (`limit`:
        those received before its boundary); it drains the rest on its exit."""
        while limit is None or limit > 0:
            with self.arrival_lock:
                if not self.profiled_foreign or limit is None and "pendant" in self.boundaries:
                    return
                summary = self.profiled_foreign.popleft()
            self._apply_profiled_foreign(summary)
            if limit is not None:
                limit -= 1

    def _apply_profiled_foreign(self, summary):
        """The eligible-profile synchronous policy, unchanged."""
        if self.closing:
            return
        lid = "pendant"
        adapter = self.registry.get(lid).adapter
        generation = self.api.generations[lid]
        observed = adapter.snapshot().generation
        pending = self.pendant_foreign
        # This /set has just cancelled one adapter generation. Any other
        # intervening cancellation (offline, uncertainty, control) fences it.
        if (pending is not None and (pending.generation != generation
                or pending.adapter_generation + 1 != observed)):
            pending = self.pendant_foreign = None
        if self.api.playbacks[lid]["running"]:
            self.api.house.ended(lid, generation, "foreign")
            self.api.clear(lid, self.clock(), "foreign", "none", detach=False)
            self.engine.pop(lid, None)
            self.owned_generations.pop(lid, None)
            pending = self.pendant_foreign = PendantForeign(
                self.api.generations[lid], adapter.snapshot().generation, summary.arrived + .7)
        if pending is None:
            return
        lamp = pending.lamps.setdefault(summary.lamp, dict(state=None, colour=False))
        state = summary.state
        if state == "TOGGLE":
            state = "ON" if lamp["state"] == "OFF" else "OFF"
        if state is not None:
            lamp["state"] = state
        lamp["colour"] |= summary.colour
        pending.adapter_generation = adapter.snapshot().generation
        pending.due = max(pending.due, summary.arrived + .7)

    def _merge_pendant_foreign(self, summary, epoch, observed):
        """Merge a no-profile event under api.lock, preserving cancellation fences."""
        from .adapters.pendant import OffReport, StateReport
        lid = "pendant"
        adapter = self.registry.get(lid).adapter
        pending = self.pendant_foreign
        current = self.api.generations[lid]
        current_epoch = self.api.run_epochs[lid]
        if epoch != current_epoch and not (pending is not None
                and pending.run_epoch == current_epoch and pending.source_epoch == epoch):
            return  # only a newer Start/Stop supersedes a queued detection
        # clear() cancels the adapter, as does ending an owned house member.
        # Events from the source run epoch need those cancellations added. Passive
        # reports observe a generation; only detections cancel one themselves.
        effective = observed + (pending.source_cancellations
            if pending is not None and epoch == pending.source_epoch else 0)
        passive = isinstance(summary, StateReport)
        if pending is not None and effective != pending.adapter_generation + int(not passive):
            pending = self.pendant_foreign = None
        if not passive and self.api.playbacks[lid]["running"]:
            cancellations = 1 + int(self.api.house._owned(lid))
            self.api.house.ended(lid, current, "foreign")
            self.api.clear(lid, self.clock(), "foreign", "none", detach=False)
            self.engine.pop(lid, None)
            self.owned_generations.pop(lid, None)
            pending = self.pendant_foreign = PendantForeign(
                self.api.generations[lid], observed + cancellations, summary.arrived + .7,
                correct_off=adapter.recent_output(summary.arrived), source_epoch=epoch,
                run_epoch=self.api.run_epochs[lid], source_cancellations=cancellations,
                arrived=summary.arrived)
            effective = observed + cancellations
        if pending is None:
            return
        if isinstance(summary, (OffReport, StateReport)):
            lamp = pending.lamps.get(summary.lamp)
            if lamp is not None and summary.arrived < pending.due:
                # OFF settles this lamp unless a later ON exposes the late
                # frame race before M1 is due. Reports never extend debounce.
                lamp["report_off"] = isinstance(summary, OffReport) or summary.state == "OFF"
            pending.adapter_generation = effective
            if not pending.lamps:
                self.pendant_foreign = None  # a report alone never creates M1
            return
        lamp = pending.lamps.setdefault(summary.lamp, dict(state=None, colour=False, report_off=False))
        state = summary.state
        if state == "TOGGLE":
            state = "ON" if lamp["state"] == "OFF" else "OFF"
        if state is not None:
            lamp["state"] = state
            lamp["report_off"] = False
        lamp["colour"] |= summary.colour
        pending.adapter_generation = effective
        pending.due = max(pending.due, summary.arrived + .7)

    def _correct_pendant_foreign(self, adapter, at):
        # Called under the API lock and the existing controller permit. The
        # adapter retains its normal journal, look floor, deadline and recovery
        # gates; every correction is consumed once, with no replay on failure.
        pending = self.pendant_foreign
        if pending is None:
            return
        lid = "pendant"
        if (self.api.generations[lid] != pending.generation
                or adapter.snapshot().generation != pending.adapter_generation
                or self.api.playbacks[lid]["running"] or adapter.truth(at=at).state != "ready"):
            self.pendant_foreign = None
            return
        if at.mono < pending.due:
            return
        eligible = tuple(lamp for lamp, summary in pending.lamps.items()
                         if summary["state"] != "OFF" and not summary["colour"]
                         and not summary.get("report_off", False))
        # A scheduler may merge the event before the in-flight receipt hands.
        # Resolve the original arrival against that final handoff too, as v2.
        correct_off = pending.correct_off or (pending.arrived is not None and adapter.recent_output(pending.arrived))
        off = tuple(lamp for lamp, summary in pending.lamps.items()
                    if correct_off and summary["state"] == "OFF" and not summary.get("report_off", False))
        if not eligible and not off:
            self.pendant_foreign = None
            return
        for lamp in (*eligible, *off):
            pending.lamps.pop(lamp)
        generation = pending.adapter_generation
        def correct(context):
            fence = DispatchContext(context.deadline, lambda: not self.closing
                and context.is_current() and adapter.snapshot().generation == generation)
            return (adapter.correct_off(off, bare_on=eligible, context=fence) if off else
                    adapter.correct_bare_on(eligible, context=fence))
        try:
            self.api.preflight(lid, at=at)
            self.api.dispatch(lid, correct)
        except AdapterError:
            self.pendant_foreign = None
            return
        except Exception:
            self.pendant_foreign = None
            raise  # scheduler keeps its fixed diagnostic; no sibling look survives
        if self.pendant_foreign is pending and pending.adapter_generation == generation:
            self.pendant_foreign = None

    @contextmanager
    def acceptance(self, light):
        """A13 final step (APIv3.acceptance), under api.lock: capture the
        acceptance time together with the boundary of received foreign events
        in both queues, merge only `light`'s ends received before it and yield
        that time. Other lights' events stay queued, in order, with their
        fences. `light`'s later arrivals wait for the outcome: on acceptance
        they are fenced against the accepted run; on a refusal they are queued
        exactly as if they arrived then. Only an accepted run binds the generic
        notifications of detections whose summaries preceded the boundary."""
        with self.arrival_lock:
            at = self.api.clock()
            while True:
                try:
                    self.pending_events.append(self.events.get_nowait())
                except Empty:
                    break
            profiled = len(self.profiled_foreign) if light == "pendant" else 0
            bindable = tuple(self.detections.values()) if light == "pendant" else ()
            self.boundaries[light] = later = []
        accepted = False
        try:
            kept = deque()
            while self.pending_events:
                event = self.pending_events.popleft()
                if event[0] == light:
                    self._process_event(event)
                else:
                    kept.append(event)
            self.pending_events = kept
            self._drain_profiled_foreign(limit=profiled)
            yield at
            accepted = True
        finally:
            with self.arrival_lock:
                del self.boundaries[light]
                for detection in bindable if accepted else ():
                    detection["run_epoch"] = self.api.run_epochs[light]
                for summary, detail in later:
                    if summary is not None:  # a no-profile pendant summary
                        self.events.put((light, self.api.run_epochs[light], summary, detail))
                    elif accepted and (detail is None or detail.get("run_epoch") != self.api.run_epochs[light]):
                        self.events.put((light, self.api.generations[light]))  # after the accepted run began
                    else:
                        self._queue_foreign(light, None, detail)
            if light == "pendant":
                self._drain_profiled_foreign()

    def process_events(self):
        # Dequeue under the controller lock as well as merge: concurrent
        # scheduler/paint drains must not apply a later cancellation first.
        # Events a final step left behind precede everything queued later.
        with self.api.lock:
            while self.pending_events:
                self._process_event(self.pending_events.popleft())
            while True:
                try:
                    event = self.events.get_nowait()
                except Empty:
                    break
                self._process_event(event)

    def _process_event(self, event):
        lid, generation = event[:2]
        if len(event) == 4:
            try:
                if not self.closing:
                    self._merge_pendant_foreign(event[2], generation, event[3])
            finally:
                # Idle/stale/closing events have also received a controller
                # decision. Never leave their admission fence latched, or
                # acknowledge a newer detection queued during this merge.
                self.registry.get(lid).adapter.acknowledge_foreign_detection(
                    getattr(event[2], "detection_sequence", 0))
            return
        if self.api.generations[lid] == generation and self.api.playbacks[lid]["running"]:
            self.api.house.ended(lid, generation, "foreign")
            self.api.clear(lid, self.clock(), "foreign", "none", detach=False)
            self.engine.pop(lid, None)
            self.owned_generations.pop(lid, None)

    def inspect(self, lid):
        adapter = self.registry.get(lid).adapter
        snapshot = adapter.snapshot()
        before = self.adapter_generations.get(lid, snapshot.generation)
        self.adapter_generations[lid] = snapshot.generation
        last_end = getattr(adapter, "last_end", lambda: None)
        owned = self.owned_generations.get(lid)
        if (snapshot.generation != before and owned and owned[0] == self.api.generations[lid]
                and snapshot.generation != owned[1] and callable(last_end) and last_end() == "foreign"):
            self.foreign(lid)
        self.process_events()
        with self.api.lock:
            if self.api.playbacks[lid]["running"]:
                truth = adapter.truth(at=self.clock())
                if snapshot.quarantine or truth.state != "ready":
                    # V2 pauses a healthy owned pendant run across connectivity
                    # loss. Its adapter fences queued work and drops receipts;
                    # recovery paints the current phase as a new first frame.
                    paused = (lid == "pendant" and adapter.config.mode == "direct"
                              and not snapshot.quarantine and truth.state in ("mqtt-disconnected", "offline"))
                    if paused:
                        self.next_frame[lid] = 0
                    else:
                        self.api.fail_playback(lid, truth.connection["blocked"] or "device-unreachable")
                        self.engine.pop(lid, None)
        # Do NOT use ReconciliationSnapshot.qualifies(): A7 relaxation is not
        # proof-based. The adapter's atomically cleared snapshot is authoritative.

    def _samples(self, lid, intent, at):
        adapter = self.registry.get(lid).adapter
        settings, recipe = intent["settings"], intent["recipe"]
        phase = self.api.phase(lid, at)
        layout = self.api._layout(lid, at)
        route = adapter.truth(at=at).connection["active"]
        if route == "home-assistant":
            row = next(r for r in self.config.lights if r.public.adapter.light == lid)
            points = [dict(id=f"entity:{i}", position=0, y=0) for i in range(len(row.ha_binding.entities))]
        elif layout.path:
            points = layout.path["points"]
        else:
            raise AdapterError("cache-stale")
        samples = []
        for index, point in enumerate(points):
            if recipe["kind"] == "still":
                weight = index if lid == "pendant" else point.get("y", 0) if route == "direct" else 0
                value = self.producer.interpolate(recipe["colours"][0], recipe["colours"][1], weight)
            else:
                offset = settings["offset"] / 360 if lid != "pendant" or index == 1 else 0
                position = point.get("position", 0) if route == "direct" else 0
                value = self.producer.track(recipe, phase + offset + position, settings)[0]
            if "ct" in value:
                value = dict(ct=round(value["ct"]))
            else:
                # Modulo can reintroduce binary tails (411.4 % 360). Keep the
                # published sample at the contract's one-decimal precision.
                value = dict(hue=round(round(value["hue"], 1) % 360, 1), sat=round(value["sat"], 4))
            samples.append(Sample(point["id"], value))
        return ColourFrame(phase, self.api.play_settings(lid), tuple(samples),
                           layout.revision if route == "direct" else None)

    def paint(self, lid):
        if self.closing:
            return
        api, adapter = self.api, self.registry.get(lid).adapter
        permit = api.controller_permits[adapter.config.credential_owner]
        if not permit.acquire(blocking=False):
            return
        try:
            with api.lock:
                if lid == "pendant" and getattr(adapter, "_profile", True) is None:
                    self.process_events()
                previous = self.engine.get(lid) or api.intents.get(lid)
                if previous and api.playbacks[lid]["running"] and previous["generation"] == api.generations[lid]:
                    layout_revision = api._layout(lid, self.clock()).revision
                    settings = api.playbacks[lid]["settings"]
                    if all(previous["settings"][k] == settings[k] for k in settings if k != "brightness"):
                        if previous["settings"]["brightness"] != settings["brightness"]:
                            previous["settings"]["brightness"] = settings["brightness"]
                            if math.isinf(self.next_frame.get(lid, 0)):
                                self.next_frame[lid] = 0
                    if (layout_revision != previous["layout_revision"] or previous["settings"] != settings
                            or previous["recipe"] != api.recipe(lid, settings["program"])):
                        if api.house._owned(lid):
                            api.house.replan(lid)
                        else:
                            # A cancel refusal must not skip the replacement generation.
                            api._invalidate_frame(lid, cancel=True, continuing=True, check=False)
                            api.generations[lid] += 1
                            api._queue_scene(lid, self.clock())
                api.collect_house_intents(light=lid)
                if lid == "pendant" and getattr(adapter, "_profile", True) is None:
                    # A report can arrive during our own cancel/replace. Merge
                    # its foreign end before admitting a replacement generation.
                    self.process_events()
                # Drain only this light: another worker must not lose its intent.
                if lid in api.intents:
                    self.engine[lid] = deepcopy(api.intents.pop(lid))
                    self.next_frame[lid] = 0
                at, p = self.clock(), api.playbacks[lid]
                if lid == "pendant":
                    self._correct_pendant_foreign(adapter, at)
                if p["running"] and p["ends_at"] is not None and at.wall >= p["ends_at"]:
                    look = p["settings"]["end"]
                    prefs = api._playback(lid, at)
                    api.clear(lid, at, "timer", look)
                    self.engine.pop(lid, None)
                    try:
                        api.preflight(lid, stop=True, at=at)
                        options = {"owner_intent": False} if "owner_intent" in inspect.signature(adapter.set_power).parameters else {}
                        options.update(api.look_brightness(lid))
                        api.dispatch(lid, lambda context: adapter.set_power(look == "default", stop=True, **options,
                            colour=prefs["favourites"][int(prefs["chosen"]) - 1]["colour"] if look == "default" else None,
                            context=context))
                    except AdapterError:
                        pass  # timer ended; no old look is retried or replayed
                    return
                intent = self.engine.get(lid)
                if intent and "timer_look" in intent:
                    self.engine.pop(lid, None)
                    if intent["generation"] == api.generations[lid]:
                        try:
                            api.preflight(lid, stop=True, at=at)
                            options = {"owner_intent": False} if "owner_intent" in inspect.signature(adapter.set_power).parameters else {}
                            options.update(api.look_brightness(lid))
                            api.dispatch(lid, lambda context: adapter.set_power(intent["timer_look"] == "default", **options,
                                stop=True, colour=intent["colour"] if intent["timer_look"] == "default" else None,
                                context=context))
                        except AdapterError:
                            pass  # no retry/replay of an expired or refused timer look
                    return
                if (not p["running"] or p.get("playing") == "effect" or not intent
                        or intent["generation"] != api.generations[lid]):
                    api.update_effect_brightness(lid)
                    self.engine.pop(lid, None)
                    return
                if at.mono < self.next_frame.get(lid, 0):
                    return
                if (lid == "pendant" and adapter.config.mode == "direct" and not adapter.snapshot().quarantine
                        and adapter.truth(at=at).state in ("mqtt-disconnected", "offline")):
                    return
                try:
                    owner_intent = intent.get("owner_intent", False)
                    api.preflight(lid, scene=p["settings"]["program"], at=at, owner_intent=owner_intent)
                    native_pendant = lid == "pendant" and adapter.config.mode == "direct"
                    if native_pendant:
                        settings, phase = api.play_settings(lid), api.phase(lid, at)
                        programs = {settings.program: intent["recipe"]}
                        options = {"start": owner_intent} if "start" in inspect.signature(adapter.apply_step).parameters else {}
                        def step(context):
                            result = adapter.apply_step(settings, phase, programs=programs, context=context, **options)
                            if getattr(adapter, "_profile", True) is None:
                                # Record queued foreign/none before dispatch can
                                # classify the cancelled completion as a failure.
                                self.process_events()
                            return result
                        result = api.dispatch(lid, step)
                    else:
                        frame = self._samples(lid, intent, at)
                        options = {}
                        if "start" in inspect.signature(adapter.apply_colours).parameters:
                            owned = self.owned_generations.get(lid)
                            options["start"] = not owned or owned[0] != api.generations[lid]
                        result = api.dispatch(lid, lambda context: adapter.apply_colours(frame, context=context, **options))
                        if result.frame is None:
                            raise AdapterError("internal")
                    intent["owner_intent"] = False
                    self.owned_generations[lid] = (api.generations[lid], adapter.snapshot().generation)
                    if native_pendant:
                        observed = adapter.pendant_snapshot()
                        p.update(lamps=deepcopy(observed["lamps"]), mqtt=observed["mqtt"])
                        p["now"]["sent"] = deepcopy(observed["sent"])
                    elif lid == "pendant":
                        p["now"]["sent"] = dict(up=frame.samples[0].colour, down=frame.samples[1].colour,
                            **asdict(frame.settings))
                    else:
                        p["now"]["sent"] = deepcopy(result.frame["sent"])
                    still = intent["recipe"]["kind"] == "still"
                    interval = max(1, min(4, max(1, p["settings"]["round"] / 24)))
                    if native_pendant:
                        interval = self.producer.step_delay(asdict(settings), phase, programs=programs)
                        if interval is not None:
                            interval = max(1, interval)
                    elif not still and not frame.settings.transition:
                        offset = frame.settings.offset / 360
                        layout = api._layout(lid, at)
                        positions = ([p["position"] for p in layout.path["points"]]
                                     if frame.layout_revision is not None else [0])
                        boundary_settings = dict(intent["settings"], offset=0)
                        programs = {frame.settings.program: intent["recipe"]}
                        interval = max(1, min(self.producer.next_boundary(boundary_settings,
                            frame.phase + position + offset, hard=True, programs=programs) for position in positions))
                    p["now"]["interval"] = None if still else public_interval(interval)
                    self.next_frame[lid] = math.inf if still else self.clock().mono + interval
                except AdapterError as error:
                    if error.word == "deadline-exceeded":
                        self.next_frame[lid] = self.clock().mono + 1
                    else:
                        api.fail_playback(lid, error.word)
                        self.engine.pop(lid, None)
        finally:
            permit.release()

    def handle(self, request):
        with self.requests:
            if self.closing:
                return 503, {"error": "deadline-exceeded"}
            self.active_requests += 1
        previous = getattr(self.receipt, "deadline", None)
        received = request.get("received_at", self.clock().mono)
        self.receipt.deadline = received + 3 if type(received) in (int, float) and math.isfinite(received) else self.clock().mono
        try:
            self.process_events()
            reply = api_v3.handle_request(self.api, request)
            if request.get("method") == "POST" and 200 <= reply[0] < 300:
                with self.api.lock:
                    for lid, playback in self.api.playbacks.items():
                        sent = playback["now"]["sent"]
                        # Native effects dispatch inside APIv3; colour receipts
                        # are tracked by paint(). Passive GETs cannot adopt an
                        # adapter generation after a foreign cancellation.
                        if playback["running"] and sent and sent.get("effect") is not None:
                            self.owned_generations[lid] = (self.api.generations[lid],
                                self.registry.get(lid).adapter.snapshot().generation)
            return reply
        finally:
            if previous is None:
                del self.receipt.deadline
            else:
                self.receipt.deadline = previous
            with self.requests:
                self.active_requests -= 1
                self.requests.notify_all()

    def close(self):
        if self.closed:
            return
        with self.requests:
            self.closing = True
        if self.api:
            with self.api.lock:
                for entry in self.registry:
                    lid = entry.config.adapter.light
                    if not entry.config.adapter.listed_only:
                        if self.api.playbacks[lid]["running"]:
                            self.api.clear(lid, self.clock(), "shutdown", "none")
                        else:
                            entry.adapter.cancel()
                self.engine.clear()
                self.pendant_foreign = None
        if self.scheduler:
            self.scheduler.close()
        for job in self.hue_jobs.values():
            try:
                job.close()
            except Exception:
                self.shutdown_errors += 1
        with self.requests:
            self.requests.wait_for(lambda: self.active_requests == 0)
        for adapter in self.adapters:
            close = getattr(adapter, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    self.shutdown_errors += 1  # previous crash marker remains authoritative
        if self.api is not None:
            self.api.close()
        library_close = getattr(self.library, "close", None)
        if callable(library_close):
            try:
                library_close()
            except Exception:
                self.shutdown_errors += 1
        for close in reversed(self.resources):
            try:
                close()
            except Exception:
                self.shutdown_errors += 1
        self.closed = True


def from_environment(*, producer, environ=None, **kwargs):
    source = os.environ if environ is None else environ
    if not enabled(source):
        return None
    return Runtime(load_config(source), producer=producer, **kwargs)


def handle_http(handler, runtime):
    """Bound before read; retain the host producer's peer/network boundary."""
    request = dict(method=handler.command, path=handler.path, peer=handler.client_address[0],
                   headers=list(handler.headers.raw_items()), body=b"")
    try:
        boundary = runtime.api._boundary(request)
        if not boundary:
            handler.reply_v3({"error": "bad-request"}, 403)
            return
        if handler.command == "POST":
            if boundary.get("x-farbspiel") != ["1"]:
                handler.reply_v3({"error": "bad-request"}, 403)
                return
            limit = api_v3.body_limit(handler.path)
            lengths = boundary.get("content-length", [])
            if (boundary.get("content-type") != ["application/json"] or "transfer-encoding" in boundary
                    or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1," + ("5" if limit == 16384 else "4") + "}", lengths[0])):
                raise AdapterError("bad-request")
            length = int(lengths[0])
            if length > limit:
                raise AdapterError("size-limit")
            handler.connection.settimeout(3)
            request["body"] = handler.rfile.read(length)
            if len(request["body"]) != length:
                raise AdapterError("bad-request")
        request["received_at"] = runtime.clock().mono
        code, value = runtime.handle(request)
    except AdapterError as error:
        code, value = error.status, error.body()
    except OSError:
        code, value = 400, {"error": "bad-request"}
    except Exception:
        code, value = 500, {"error": "internal"}
    handler.reply_v3(value, code, deadline=request.get("received_at", runtime.clock().mono) + 3)


def serve(producer):
    previous_umask = os.umask(0o077)
    try:
        return _serve(producer)
    finally:
        os.umask(previous_umask)


def bounded_server(base):
    """One shared 16-handler gate for all listeners; no refusal thread."""
    class BoundedServer(base):
        slots = threading.BoundedSemaphore(16)

        def process_request(self, request, address):
            if not self.slots.acquire(blocking=False):
                # Capacity refusal has no application acceptance or side
                # effect. Never spawn another thread just to reject it.
                try:
                    request.settimeout(.1)
                    request.sendall(b'HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\nContent-Type: application/json\r\nCache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\nContent-Length: 29\r\n\r\n{"error":"deadline-exceeded"}')
                except OSError:
                    pass
                self.shutdown_request(request)
                return
            try:
                super().process_request(request, address)
            except Exception:
                self.slots.release()
                raise

        def process_request_thread(self, request, address):
            try:
                super().process_request_thread(request, address)
            finally:
                self.slots.release()
    return BoundedServer


def _serve(producer):
    """V3-only process branch. Never initialize/read the v2 controller store."""
    options = producer.runtime_options()
    producer.TOPICS, producer.ALLOWED_HOSTS, producer.NETWORKS = options["topics"], options["hosts"], options["networks"]
    runtime = from_environment(producer=producer, allowed_hosts=options["hosts"])
    stop = threading.Event()
    previous = {}
    try:
        page, csp = producer.load_page()
        scene, scene_etag = producer.load_scene()
        BoundedServer = bounded_server(producer.Server)
        for sig in (producer.signal.SIGTERM, producer.signal.SIGINT):
            previous[sig] = producer.signal.signal(sig, lambda *args: stop.set())
        with producer.ExitStack() as stack:
            servers = [stack.enter_context(BoundedServer((address, options["port"]), producer.Handler))
                       for address in options["addresses"]]
            for server in servers:
                server.v3_runtime, server.page, server.csp = runtime, page, csp
                server.scene, server.scene_etag = scene, scene_etag
                threading.Thread(target=server.serve_forever, daemon=True).start()
            runtime.start()
            try:
                stop.wait()
            finally:
                runtime.close()
                for server in servers:
                    server.shutdown()
    finally:
        runtime.close()
        for sig, old in previous.items():
            producer.signal.signal(sig, old)
