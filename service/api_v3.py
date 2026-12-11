"""Device-free v3 request handlers and integration seams.

``APIv3.handle(request)`` returns (HTTP status, JSON body). A request contains
method, path, peer, headers (pairs, preserving duplicates), and body (UTF-8
bytes). No function opens a socket, reads a credential, or refreshes an adapter.
The host supplies bounded, cached adapters and a library implementation. The
included MemoryLibrary is explicitly a stand-in, never a durable service store.
Scene starts accept intent; the shared engine must dispatch subsequent frames.
Durable libraries restore idle runtime at construction and enable a background
settings/end maintenance thread. Hosts call close() before releasing their
adapters/state directory; maintain() is also available for deterministic ticks.
"""

from collections import OrderedDict
from contextlib import contextmanager, ExitStack
from copy import copy, deepcopy
from dataclasses import replace
from decimal import Decimal
from email.message import Message
import ipaddress
import inspect
import json
import math
import re
import secrets
from threading import Condition, Event, Lock, RLock, Thread, local
from time import monotonic
from typing import Callable, Protocol

from .adapters.base import (AdapterError, DispatchContext, DispatchResult, EffectRef, Effects, Layout, Moment, PlaySettings,
                            MAX_RESPONSE_BYTES, connection_truth, deferred_close, public_times, valid_text)
from .lights import LightRegistry
from .house import DispatchDecision, House, Intent, LibraryView
from .layout_overlay import ControllerLayouts, stage_layout_write

MAX_REVISION = 9007199254740991
TIME_MAX = 253402300799.9999
RECIPE_KEYS = frozenset(("kind", "colours", "tempo", "bri", "transition", "plays", "direction"))
SCENE_KEYS = RECIPE_KEYS | {"name"}
PLAY_KEYS = frozenset(("program", "round", "brightness", "offset", "duration", "end",
                       "transition", "plays", "direction"))
ROOT_ACTIONS = ("create", "update", "delete", "override", "reset", "hide", "restore")
LIBRARY_ROUTES = {"/api/scenes/" + action for action in ROOT_ACTIONS} | {
    "/api/favourites", "/api/chosen", "/api/scenes/targets", "/api/scenes/target",
    "/api/lights/layout", "/api/lights/connection", "/api/lights/participation"}
POST_ROUTES = LIBRARY_ROUTES | {"/api/settings", "/api/start", "/api/stop",
    "/api/pairing/start", "/api/effects/play", "/api/house/start", "/api/house/stop"}
INHERITED = {"/api/settings", "/api/start", "/api/stop", "/api/favourites", "/api/chosen"} | {
    "/api/scenes/" + action for action in ROOT_ACTIONS}
DETAIL = re.compile(r"/api/(?:lights/([a-z0-9-]{1,24})/(layout|effects|frame)|scenes/([a-z0-9-]{1,24})/(targets))\Z")
CONTROL_ERRORS = {"listed-only", "unsupported", "ha-unbound", "layout-size-limit", "syncing",
    "sync-unknown", "cache-stale", "not-paired", "needs-secret", "device-unreachable",
    "ambiguous-command", "mqtt-disconnected", "deadline-exceeded"}
# A13: part of a conditional Start's deadline reserved for its final step.
# Preparation and admission end this much earlier, so a mismatch observable
# within the original deadline still answers 409, and commit rechecks it.
A13_RESERVE_SECONDS = .25


def integer(value, low, high):
    return type(value) is int and low <= value <= high


def number(value, low, high):
    if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
        return False
    return Decimal(str(value)).as_tuple().exponent >= -4


def identifier(value):
    return isinstance(value, str) and re.fullmatch(r"[a-z0-9-]{1,24}", value) is not None


def own_id(value):
    return isinstance(value, str) and re.fullmatch(r"mine-[0-9a-f]{16}", value) is not None


def colour_valid(value, positioned=False):
    if not isinstance(value, dict):
        return False
    extra = {"position"} if positioned else set()
    return ((value.keys() == {"ct"} | extra and integer(value["ct"], 153, 500)
             or value.keys() == {"hue", "sat"} | extra
             and number(value["hue"], 0, 720) and number(value["sat"], 0, 100))
            and (not positioned or number(value["position"], 0, 1)))


def recipe_valid(value):
    if not isinstance(value, dict) or value.keys() != RECIPE_KEYS:
        return False
    colours = value["colours"]
    if (not isinstance(colours, list) or not integer(value["bri"], 1, 100)
            or not integer(value["transition"], 0, 100)
            or value["plays"] not in ("loop", "pingpong")
            or value["direction"] not in ("forward", "reverse")):
        return False
    if value["kind"] == "still":
        return (len(colours) == 2 and all(colour_valid(c) for c in colours)
                and value["tempo"] is None and value["transition"] == 0
                and value["plays"] == "loop" and value["direction"] == "forward")
    return (value["kind"] == "moving" and 2 <= len(colours) <= 8
            and all(colour_valid(c, True) for c in colours)
            and all(a["position"] < b["position"] for a, b in zip(colours, colours[1:]))
            and integer(value["tempo"], 2, 3600)
            and (value["plays"] != "loop" or colours[-1]["position"] - colours[0]["position"] < 1))


def scene_valid(value):
    return (isinstance(value, dict) and value.keys() == SCENE_KEYS
            and valid_text(value["name"], scalar_limit=32)
            and recipe_valid({k: value[k] for k in RECIPE_KEYS}))


def favourites_valid(value):
    return (isinstance(value, list) and len(value) == 6 and all(
        isinstance(f, dict) and f.keys() == {"id", "name", "colour"} and f["id"] == str(i)
        and valid_text(f["name"], scalar_limit=32) and colour_valid(f["colour"])
        for i, f in enumerate(value, 1)))


def default_favourites():
    return [dict(id=str(i), name=name, colour=colour) for i, (name, colour) in enumerate(zip(
        ("Daylight", "Cool", "Neutral", "Warm", "Candle", "Amber"),
        ({"ct": 165}, {"ct": 220}, {"ct": 270}, {"ct": 370}, {"ct": 455}, {"hue": 30, "sat": 70})), 1)]


def _object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise AdapterError("bad-request")
        value[key] = item
    return value


def _decimal(token):
    if "e" in token.lower() or "." in token and len(token.split(".")[1]) > 4:
        raise AdapterError("bad-request")
    return float(token)


def _json_safe(value):
    if isinstance(value, str):
        value.encode("utf-8", "strict")
    elif type(value) is float and not math.isfinite(value):
        raise AdapterError("bad-request")
    elif isinstance(value, dict):
        for k, v in value.items():
            _json_safe(k)
            _json_safe(v)
    elif isinstance(value, list):
        for item in value:
            _json_safe(item)


def parse_body(body, *, limit=1024, empty=False):
    if not isinstance(body, bytes):
        raise AdapterError("bad-request")
    if len(body) > limit:
        raise AdapterError("size-limit")
    try:
        value = ({} if empty and not body else json.loads(body.decode("utf-8"), object_pairs_hook=_object,
                    parse_float=_decimal, parse_constant=lambda _: (_ for _ in ()).throw(AdapterError("bad-request"))))
        if not isinstance(value, dict):
            raise AdapterError("bad-request")
        _json_safe(value)
        return value
    except (ValueError, UnicodeError, RecursionError, OverflowError):
        raise AdapterError("bad-request") from None


def encode_response(value):
    """Compact UTF-8, no exponents, no incidental ASCII escaping; also for wire."""
    def emit(item):
        if item is None or type(item) in (str, bool, int):
            return json.dumps(item, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if type(item) is float and math.isfinite(item):
            result = format(Decimal(str(item)), "f").rstrip("0").rstrip(".") if "." in str(item) else format(Decimal(str(item)), "f")
            return "0" if item == 0 else result
        if isinstance(item, (list, tuple)):
            return "[" + ",".join(emit(v) for v in item) + "]"
        if isinstance(item, dict):
            return "{" + ",".join(emit(k) + ":" + emit(v) for k, v in item.items()) + "}"
        raise AdapterError("internal")
    try:
        body = emit(public_times(value)).encode("utf-8")
    except (ValueError, UnicodeError, RecursionError):
        raise AdapterError("internal") from None
    if len(body) > MAX_RESPONSE_BYTES:
        raise AdapterError("size-limit")
    return body


def body_limit(path):
    if path in ("/api/scenes/targets", "/api/lights/layout"):
        return 16384
    if path in ("/api/favourites", "/api/chosen") or path in {"/api/scenes/" + a for a in ROOT_ACTIONS}:
        return 4096
    return 1024


def parse_operation(values):
    if not values:
        return None
    if len(values) != 1 or not isinstance(values[0], str):
        raise AdapterError("bad-request")
    match = re.fullmatch(r"([0-9a-f]{16})\.([1-9][0-9]{0,8})", values[0])
    if not match:
        raise AdapterError("bad-request")
    return match[1], int(match[2])


class OperationLedger:
    def __init__(self):
        self.clients = OrderedDict()

    def consume(self, operation, lane):
        if operation is None:
            return
        client, counter = operation
        lanes = self.clients.pop(client, {})
        previous = lanes.get(lane, 0)
        self.clients[client] = lanes
        if len(self.clients) > 32:
            self.clients.popitem(last=False)
        if counter <= previous:
            raise AdapterError("stale")
        lanes[lane] = counter


class Library(Protocol):
    """One writer; transaction callbacks run under the bound controller lock.

    transact is called WITHOUT that lock. It recaptures/revalidates a private
    controller plan after I/O and publishes its effects with the committed view.
    """
    def view(self) -> dict: ...
    def bind(self, *, lock, capture, saved) -> None: ...
    def runtime(self) -> dict: ...
    def transact(self, candidate: dict, *, expect: int | None, deadline: float,
                 clock: Callable[[], Moment], transaction) -> None: ...
    def commit(self, candidate: dict, *, expect: int | None, deadline: float,
               clock: Callable[[], Moment]) -> None: ...
    def save_background(self, *, blocking=False, timeout=None): ...
    def repair(self, *, blocking=False): ...


class ControllerPlayback:
    """Live house view of API-owned state; contains no playback or generation.

    House is a planning library. Every property reads/writes the same controller
    tables as individual routes, settings, timers and engine completion fences.
    """
    _fields = {"settings", "running", "started_at", "ends_at", "last_end"}

    def __init__(self, api, light):
        object.__setattr__(self, "api", api)
        object.__setattr__(self, "light", light)

    def __getattr__(self, name):
        api, light = self.api, self.light
        p = api.playbacks[light]
        if name in self._fields:
            return p[name]
        if name in ("phase", "sent"):
            return p["now"][name]
        if name == "phase_at":
            return api.phase_at[light]
        if name == "generation":
            return api.generations[light]
        if name == "chosen_colour":
            prefs = api._playback(light, api.clock())
            return deepcopy(prefs["favourites"][int(prefs["chosen"]) - 1]["colour"])
        raise AttributeError(name)

    def __setattr__(self, name, value):
        api, light = self.api, self.light
        p = api.playbacks[light]
        if name in self._fields:
            p[name] = value
            if name == "running":
                # House starts/stops use this projection rather than begin/clear.
                api.run_epochs[light] += 1
            if name == "running" and light != "pendant":
                p["playing"] = "scene" if value else None
        elif name in ("phase", "sent"):
            p["now"][name] = value
            if name == "sent" and value is None:
                p["now"]["interval"] = None
        elif name == "phase_at":
            api.phase_at[light] = value
        elif name == "generation":
            api.generations[light] = value
            api.intents.pop(light, None)
            api.local_result(api.registry.get(light).adapter.cancel())
        else:
            raise AttributeError(name)

    def phase_now(self, at):
        return self.api.phase(self.light, at)

    def replan_generation(self):
        """Fence old frames while the same house run keeps lamp ownership."""
        self.api.generations[self.light] += 1
        self.api.intents.pop(self.light, None)
        self.api._invalidate_frame(self.light, cancel=True, continuing=True)


class Layouts(Protocol):
    def read(self, api: "APIv3", light: str, at: Moment): ...
    def stage(self, api: "APIv3", value: dict, candidate: dict, at: Moment) -> None: ...


class MemoryLibrary:
    """In-memory stand-in for the future v3 extension of OPS-866's library."""
    def __init__(self, programs):
        self.state = dict(library_revision=0, library_pending=False, programs=deepcopy(programs),
                          hidden_programs=[], scene_targets={p["id"]: {"pendant": {"source": "self"}} for p in programs},
                          layout_overlays={}, light_states={}, builtin_overrides={})
        self._factory = deepcopy(programs)
        self.fail = False
        # Serial precedes the bound controller lock; bind replaces only lock.
        # Distinct creation sites keep lock-order probes from conflating them.
        self.lock = RLock()
        self.serial = Lock()
        self.maintenance_enabled = False
        self._runtime = {}

    def bind(self, *, lock, capture, saved):
        self.lock, self.capture, self.saved = lock, capture, saved

    def runtime(self):
        with self.lock:
            return {lid: dict(deepcopy(self.state["light_states"].get(lid, {})), **deepcopy(value))
                    for lid, value in self._runtime.items()}

    def view(self):
        with self.lock:
            return deepcopy(self.state)

    def transact(self, candidate, *, expect, deadline, clock, transaction):
        # Keep legacy fake commit overrides working on a detached publication.
        # Their fsync simulation cannot expose its candidate before apply.
        if not self.serial.acquire(timeout=max(0, deadline - clock().mono)):
            raise AdapterError("persistence-failed")
        try:
            with self.lock:
                transaction.validate()
                if candidate["library_revision"] != self.state["library_revision"]:
                    raise AdapterError("stale")
                staged = copy(self)
                staged.state = deepcopy(self.state)
                proposed = deepcopy(candidate)
                proposed["library_revision"] += 1
                proposed["library_pending"] = False
                transaction.prepare(proposed)
                self.state["library_pending"] = True
            try:
                staged.commit(candidate, expect=expect, deadline=deadline, clock=clock)
                with self.lock:
                    transaction.validate()
                    plan = transaction.prepare(staged.view())
                    transaction.validate()
                    self.state = staged.state
                    transaction.apply(plan)
                    self._runtime = {lid: {key: deepcopy(p[key]) for key in ("settings", "last_end")}
                                     for lid, p in transaction.runtime(plan).items()}
            except Exception:
                if hasattr(staged, "repair_pending"):
                    self.repair_pending = staged.repair_pending
                raise
            finally:
                with self.lock:
                    self.state["library_pending"] = False
        finally:
            self.serial.release()

    def save_background(self, *, blocking=False, timeout=None):
        acquired = (self.serial.acquire(timeout=max(0, timeout)) if timeout is not None
                    else self.serial.acquire(blocking=blocking))
        if not acquired:
            return False, None
        try:
            with self.lock:
                captured = self.capture()
                self._runtime = {lid: {key: deepcopy(p[key]) for key in ("settings", "last_end")}
                                 for lid, p in captured.items()}
                self.saved(captured)
                return True, captured
        finally:
            self.serial.release()

    def repair(self, *, blocking=False):
        return self.save_background(blocking=blocking)[0]

    def commit(self, candidate, *, expect, deadline, clock):
        if expect is not None and expect != self.state["library_revision"]:
            raise AdapterError("stale")
        if self.state["library_revision"] == MAX_REVISION:
            raise AdapterError("bad-request")
        if self.fail or clock().mono >= deadline:
            raise AdapterError("persistence-failed")
        value = deepcopy(candidate)
        value["library_revision"] = self.state["library_revision"] + 1
        value["library_pending"] = False
        self.state = value


class _PlanAdapter:
    """Closed passive facade: record only bounded local publication effects.

    No transport, pairing, frame publication or refresh method is available to
    a private plan. Config objects and adapter implementations remain shared
    read-only; only configure_connection replaces the facade's config value.
    """
    _reads = frozenset(("observe", "truth", "capabilities", "read_layout", "read_effects",
                        "effect_list_valid", "connection_refusal"))

    def __init__(self, adapter, actions):
        self._adapter, self._actions, self.config = adapter, actions, adapter.config

    def __getattr__(self, name):
        if name in self._reads:
            return getattr(self._adapter, name)
        raise AttributeError(name)

    def _record(self, method, **value):
        self._actions.append((self.config.light, method, value))
        return DispatchResult("accepted")

    def cancel(self):
        return self._record("cancel")

    def clear_frame(self):
        return self._record("clear_frame")

    def frame_handoff(self, *, cancel=False):
        if callable(getattr(self._adapter, "frame_handoff", None)):
            return self._record("frame_handoff", cancel=cancel)
        return self._record("cancel" if cancel else "clear_frame")

    def configure_connection(self, *, mode, fallback):
        self.config = replace(self.config, mode=mode, fallback=fallback)
        return self._record("configure_connection", mode=mode, fallback=fallback)


class _LibraryTransaction:
    """Rebasable controller plan. Never installed until durable acknowledgement."""
    _tables = ("playbacks", "phase_at", "generations", "run_epochs", "intents")
    _house_fields = ("run", "program", "started_at", "run_revision", "members", "intents")

    def __init__(self, api, path, value, before, candidate, at, deadline, created, repaired, overlay, participation):
        self.api, self.path, self.value = api, path, deepcopy(value)
        self.before, self.candidate = before, candidate
        self.at, self.deadline, self.created, self.repaired = at, deadline, created, repaired
        self.overlay, self.participation = overlay, participation
        self.response = None

    def validate(self):
        api, value = self.api, self.value
        if self.overlay is not None:
            current = api._view()
            if current["library_revision"] != self.overlay.base_revision:
                raise AdapterError("stale")
            adapter = api.registry.require_control(self.overlay.light).adapter
            edit = stage_layout_write(value, config=adapter.config,
                library_revision=current["library_revision"], device=adapter.read_layout(at=api.clock()),
                overlay=current["layout_overlays"].get(self.overlay.light))
            if edit != self.overlay:
                # Observation time may change while geometry stays identical.
                # Effective revision and membership/placements fence the edit.
                if (edit.overlay != self.overlay.overlay or edit.layout.revision != self.overlay.layout.revision
                        or edit.base_layout_revision != self.overlay.base_layout_revision):
                    raise AdapterError("stale")
        if self.path == "/api/lights/connection":
            adapter = api.registry.require_control(value["light"]).adapter
            prefs = self.candidate["light_states"][value["light"]]
            refusal = adapter.connection_refusal(mode=prefs["mode"], fallback=prefs["fallback"])
            if refusal:
                raise AdapterError(refusal)

    def prepare(self, view):
        api = self.api
        shadow = copy(api)
        for field in self._tables:
            setattr(shadow, field, deepcopy(getattr(api, field)))
        shadow.restored_ha_unbound = set(api.restored_ha_unbound)
        actions = []
        shadow.registry = copy(api.registry)
        shadow.registry._lights = {lid: replace(entry, adapter=_PlanAdapter(entry.adapter, actions))
                                   for lid, entry in api.registry._lights.items()}
        shadow.library = MemoryLibrary(api.factory)
        shadow.library.state = deepcopy(view)
        shadow.house = copy(api.house)
        for field in self._house_fields:
            setattr(shadow.house, field, deepcopy(getattr(api.house, field)))
        shadow.house.registry = shadow.registry
        shadow.house.playbacks = {lid: ControllerPlayback(shadow, lid) for lid in shadow.playbacks}
        shadow.house.read_library = shadow.house_library
        shadow.house.read_layout = lambda light, *, at: shadow._layout(light, at)
        shadow.house.read_truth = shadow._truth
        shadow._library_effects(self.path, self.value, self.before, view, api.clock(), self.deadline,
                               self.repaired, self.participation)
        # Stable transaction-owned end timestamps avoid another disk write just
        # because a guard capture happened later. Independent ends stay intact.
        for lid, playback in shadow.playbacks.items():
            if playback["last_end"] != api.playbacks[lid]["last_end"] and playback["last_end"] is not None:
                playback["last_end"]["at"] = self.at.wall
        projected = shadow.status(at=api.clock())
        encode_response(dict(id=self.created, status=projected) if self.created else projected)
        return shadow, actions

    @staticmethod
    def runtime(plan):
        return plan[0]._runtime_capture()

    def apply(self, plan):
        api, (shadow, actions) = self.api, plan
        for field in self._tables:
            setattr(api, field, getattr(shadow, field))
        for field in self._house_fields:
            setattr(api.house, field, getattr(shadow.house, field))
        for lid, method, value in actions:
            api.local_result(getattr(api.registry.get(lid).adapter, method)(**value))
        api.restored_ha_unbound = shadow.restored_ha_unbound
        api._runtime_saved(api._runtime_capture())
        view = api._view()
        view["library_pending"] = False
        status = api.status(at=api.clock(), view=view)
        self.response = (201, dict(id=self.created, status=status)) if self.created else (200, status)


class APIv3:
    def __init__(self, registry: LightRegistry, library: Library, *, clock, read_guard=None,
                 layouts: Layouts | None = None, allowed_hosts=("127.0.0.1", "localhost"), id_factory=None,
                 request_boundary=None):
        self.registry, self.library, self.clock = registry, library, clock
        self.layouts = layouts or ControllerLayouts()
        self.factory = deepcopy(getattr(library, "_factory", library.view()["programs"]))
        self.allowed_hosts = frozenset(allowed_hosts)
        # A trusted producer may supply its existing network/header policy.
        # Standalone APIs and the fake retain the loopback-only default.
        self.request_boundary = request_boundary
        self.id_factory = id_factory or (lambda: "mine-" + secrets.token_hex(8))
        self.lock, self.operations = RLock(), OperationLedger()
        self.library_permit = Lock()
        self.operation_lock = Lock()
        self.house_permit = Lock()
        self.controller_permits = {entry.config.adapter.credential_owner: Lock() for entry in registry}
        self.waiter_lock = Lock()
        self.waiter_changed = Condition()
        self.waiter_sequence = 0
        self.controller_waiters = {}
        self.dispatching = set()
        self.playbacks, self.phase_at = {}, {}
        self.generations = {}
        self.run_epochs = {}  # lifecycle only; settings/layout/replans keep it
        self.intents = {}
        self.restored_ha_unbound = set()
        # A13: a host that owns timer or foreign end sources installs an
        # I/O-free callable(at) here; see _settle_ends.
        self.settle_ends = None
        self._a13 = local()  # per request thread: deferred closes, provisional waiter
        self.library.bind(lock=self.lock, capture=self._runtime_capture, saved=self._runtime_saved)
        view = library.view()
        self._validate_catalogue(view)
        for light in registry:
            lid = light.config.adapter.light
            settings = dict(light=lid, program="rainbow", round=48, brightness=80, offset=0,
                            duration=120, end="default", transition=100, plays="loop", direction="forward")
            if not any(p["id"] == "rainbow" for p in view["programs"] + view["hidden_programs"]):
                settings["program"] = (view["programs"] + view["hidden_programs"])[0]["id"]
            self.playbacks[lid] = dict(running=False, started_at=None, ends_at=None, last_end=None,
                settings=settings, now=dict(phase=0, interval=None, sent=None), favourites=default_favourites(), chosen="4")
            if lid == "pendant":
                self.playbacks[lid].update(lamps=dict(up="unknown", down="unknown"), mqtt="disconnected")
            else:
                self.playbacks[lid]["playing"] = None
            self.phase_at[lid] = clock().mono
            self.generations[lid] = 0
            self.run_epochs[lid] = 0
        for lid, value in library.runtime().items():
            if lid not in self.playbacks:
                continue
            self.playbacks[lid].update({key: deepcopy(value[key]) for key in
                ("settings", "last_end", "favourites", "chosen") if key in value})
            adapter = registry.get(lid).adapter
            if not adapter.config.listed_only and (adapter.config.mode != value.get("mode", adapter.config.mode)
                    or adapter.config.fallback != value.get("fallback", adapter.config.fallback)):
                try:
                    self.local_result(adapter.configure_connection(mode=value["mode"], fallback=value["fallback"]))
                except AdapterError as error:
                    # Preserve the selected HA route without publishing an
                    # invalid adapter configuration or silently using direct.
                    # A refused optional fallback alone keeps the applied route.
                    if error.word == "ha-unbound" and value["mode"] == "home-assistant":
                        self.restored_ha_unbound.add(lid)
                    log = getattr(library, "log", lambda _: None)
                    log("lightycon: saved connection preference refused")
        self.house = House(registry, {lid: ControllerPlayback(self, lid) for lid in self.playbacks},
            self.house_library, clock=clock, lock=self.lock, read_guard=read_guard,
            read_layout=lambda light, *, at: self._layout(light, at), read_truth=self._truth)
        # Reserve a maximum-shape status for this entire admitted inventory.
        self.reserved_status_bytes = self.status_size_reservation()
        if self.reserved_status_bytes > MAX_RESPONSE_BYTES:
            raise AdapterError("size-limit")
        encode_response(self.status())
        self._runtime_saved(self._runtime_capture())
        self._maintenance_stop = Event()
        self._maintenance_thread = None
        self._closed = False
        if getattr(library, "maintenance_enabled", False):
            self._maintenance_thread = Thread(target=self._maintain, daemon=True)
            self._maintenance_thread.start()

    def _runtime_capture(self):
        """Called under lock; never store running/sent, phase or house state."""
        return {lid: dict(settings=deepcopy(p["settings"]), last_end=deepcopy(p["last_end"]),
                          running=p["running"], sent=deepcopy(p["now"]["sent"]))
                for lid, p in self.playbacks.items()}

    @staticmethod
    def _persisted_runtime(runtime):
        return {lid: {key: deepcopy(p[key]) for key in ("settings", "last_end")}
                for lid, p in runtime.items()}

    def _runtime_saved(self, captured):
        self._saved_runtime = self._persisted_runtime(captured)

    def maintain(self):
        """One nonblocking maintenance pass, with I/O outside the state lock.

        A saver clears dirty only for its captured settings/end image. Changes
        arriving during its write remain dirty for the next pass. Repair uses
        that same writer and can never replay a rejected library transaction.
        """
        with self.lock:
            dirty = self._persisted_runtime(self._runtime_capture()) != self._saved_runtime
            repair = getattr(self.library, "repair_pending", False)
            if (dirty or repair) and getattr(self.library, "retry_at", 0) > getattr(self.library, "monotonic", monotonic)():
                return False
        if repair:
            return self.library.repair(blocking=False)
        if dirty:
            return self.library.save_background(blocking=False)[0]
        return True

    def _maintain(self):
        while not self._maintenance_stop.wait(.1):
            self.maintain()

    def close(self, *, timeout=2.):
        """Stop maintenance and attempt one final save within a shared budget.

        Native filesystem calls may not be cancellable. A daemon owns that
        final attempt so neither storage nor writer contention can hold close.
        """
        if self._closed:
            return
        self._closed = True
        expires = monotonic() + max(0, timeout)
        self._maintenance_stop.set()
        if self._maintenance_thread is not None:
            self._maintenance_thread.join(min(.2, max(0, expires - monotonic())))
        with self.lock:
            dirty = self._persisted_runtime(self._runtime_capture()) != self._saved_runtime
            repair = getattr(self.library, "repair_pending", False)
        if dirty or repair:
            saver = Thread(target=lambda: self.library.save_background(
                blocking=True, timeout=max(0, expires - monotonic())), daemon=True)
            saver.start()
            saver.join(max(0, expires - monotonic()))

    def _view(self):
        return self.library.view()

    def house_library(self):
        view = self._view()
        return LibraryView(view["library_revision"], view["library_pending"],
            {p["id"]: {k: deepcopy(p[k]) for k in RECIPE_KEYS}
             for p in view["programs"] + view["hidden_programs"]},
            frozenset(p["id"] for p in view["programs"]), deepcopy(view["scene_targets"]),
            {lid: view["light_states"].get(lid, {}).get("house_enabled",
                self.registry.get(lid).config.adapter.house_enabled) for lid in self.playbacks})

    @staticmethod
    def local_result(result):
        if not isinstance(result, DispatchResult):
            raise AdapterError("internal")
        if result.error:
            raise AdapterError(result.error)
        return result

    def _validate_catalogue(self, view):
        all_entries = view["programs"] + view["hidden_programs"]
        ids = []
        for p in all_entries:
            if (not isinstance(p, dict) or p.keys() != {"id", "names", "group", "kind", "colours", "tempo", "bri",
                    "transition", "plays", "direction", "season", "edited"}
                    or not identifier(p["id"]) or not recipe_valid({k: p[k] for k in RECIPE_KEYS})
                    or not isinstance(p["names"], dict) or p["names"].keys() != {"en", "de"}
                    or any(not valid_text(n, scalar_limit=32) for n in p["names"].values())
                    or p["group"] not in ("season", "mood", "nature", "colour", "mine")
                    or (p["group"] == "mine") != own_id(p["id"]) or type(p["edited"]) is not bool
                    or own_id(p["id"]) and p["edited"] or not self._season_valid(p["season"])):
                raise AdapterError("bad-request")
            ids.append(p["id"])
        if (not all_entries or len(ids) != len(set(ids)) or len(ids) > 63
                or sum(own_id(i) for i in ids) > 32 or any(own_id(p["id"]) for p in view["hidden_programs"])):
            raise AdapterError("bad-request")

    @staticmethod
    def _season_valid(value):
        if value is None:
            return True
        if not isinstance(value, dict) or value.keys() != {"from", "to"}:
            return False
        from datetime import date
        try:
            if any(not isinstance(v, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", v) for v in value.values()):
                return False
            return 0 <= (date.fromisoformat(value["to"]) - date.fromisoformat(value["from"])).days <= 92
        except ValueError:
            return False

    def scene(self, scene, *, visible=False, view=None):
        view = view or self._view()
        for entry in view["programs"] + ([] if visible else view["hidden_programs"]):
            if entry["id"] == scene:
                return entry
        raise AdapterError("bad-request")

    def target(self, light, scene, *, house=False, view=None):
        view = view or self._view()
        mapping = view["scene_targets"][scene]
        return mapping.get(light, None if house else {"source": "self"})

    def recipe(self, light, scene, *, view=None):
        view = view or self._view()
        target = self.target(light, scene, view=view)
        return target if target["source"] != "self" else self.scene(scene, view=view)

    def _layout(self, light, at):
        if light in self.restored_ha_unbound:
            return Layout("unsupported", reason="home-assistant")
        value = self.layouts.read(self, light, at) if self.layouts else self.registry.get(light).adapter.read_layout(at=at)
        try:
            encode_response(value.envelope(light))
        except AdapterError as exc:
            if exc.word != "size-limit":
                raise
            return Layout("unavailable", reason="size-limit")
        return value

    def _effects(self, light, at):
        if light in self.restored_ha_unbound:
            return Effects("unsupported", reason="not-supported")
        value = self.registry.get(light).adapter.read_effects(at=at)
        try:
            encode_response(value.envelope(light))
        except AdapterError as exc:
            if exc.word != "size-limit":
                raise
            return Effects("unavailable", reason="size-limit")
        return value

    def phase(self, light, at):
        p = self.playbacks[light]
        phase = p["now"]["phase"]
        if p["running"] and p.get("playing") != "effect":
            phase = (phase + (at.mono - self.phase_at[light]) / p["settings"]["round"]) % 1
        return phase

    def _playback(self, light, at):
        value = deepcopy(self.playbacks[light])
        value["now"]["phase"] = math.floor(self.phase(light, at) * 10000) / 10000
        if light == "pendant":
            truth = self._truth(light, at=at)
            value["mqtt"] = "connected" if truth.state == "ready" and self._connection_config(light).mode == "direct" else "disconnected"
        prefs = self._view()["light_states"].get(light, {})
        for key in ("favourites", "chosen"):
            if key in prefs:
                value[key] = deepcopy(prefs[key])
        return value

    def _connection_config(self, light):
        config = self.registry.get(light).adapter.config
        return replace(config, mode="home-assistant") if light in self.restored_ha_unbound else config

    def _truth(self, light, *, at=None):
        adapter = self.registry.get(light).adapter
        if light not in self.restored_ha_unbound:
            return adapter.truth(at=at)
        # Pin the refused selection until a durable connection write or restart.
        # Reuse the ordered truth table so sync/quarantine still take precedence.
        observation = replace(adapter.observe(), selected="home-assistant", ha_bound=False)
        return connection_truth(self._connection_config(light), observation, at or self.clock())

    def status(self, *, at=None, view=None, playbacks=None):
        at, view = at or self.clock(), view or self._view()
        playbacks = playbacks or {light.config.adapter.light: self._playback(light.config.adapter.light, at)
                                  for light in self.registry}
        entries = self.registry.status_entries(playbacks, at=at)
        for entry in entries:
            prefs = view["light_states"].get(entry["id"], {})
            for key in ("favourites", "chosen"):
                if key in prefs:
                    entry["playback"][key] = deepcopy(prefs[key])
            entry["house_enabled"] = prefs.get("house_enabled", entry["house_enabled"]) and entry["state"] != "listed-only"
            entry["layout"] = self._layout(entry["id"], at).summary()
            entry["effects"] = self._effects(entry["id"], at).summary()
            if entry["layout"]["reason"] in ("invalid-layout", "orientation-unconfirmed"):
                entry["capabilities"]["spatial"] = False
            if entry["layout"]["reason"] == "size-limit":
                entry["capabilities"]["spatial"] = False
            if entry["effects"]["reason"] == "size-limit":
                entry["capabilities"]["effects"] = False
            config = self._connection_config(entry["id"])
            if entry["id"] in self.restored_ha_unbound:
                truth = self._truth(entry["id"], at=at)
                entry.update(state=truth.state, paired=truth.paired, reachable=truth.reachable,
                             connection=deepcopy(truth.connection))
                entry["capabilities"].update(on_off=False, colour=False, effects=False, brightness=False,
                                             spatial=False, pairing="none", transport=None)
            entry["mode"] = config.mode
            entry["connection"]["fallback"] = config.fallback
        result = dict(contract_version=3, library_revision=view["library_revision"],
                      library_pending=view["library_pending"], server_time=at.wall,
                      programs=deepcopy(view["programs"]), hidden_programs=deepcopy(view["hidden_programs"]), lights=entries)
        result.update(deepcopy(entries[0]["playback"]))
        encode_response(result)
        return public_times(result)

    def status_size_reservation(self, *, lights=None):
        """Conservative escaped maximum, including all 63 entries and live sends.

        Four-byte Unicode scalars maximize bounded scalar names; backslashes
        maximize byte-bounded EffectRef. Arrays use maximum type cardinalities.
        Catalogue item size is reserved uniformly, including full seasons.
        """
        at = Moment(TIME_MAX, self.clock().mono)
        value = self.status(at=at)
        four = "\U0010ffff"
        entry = dict(id="x" * 24, names=dict(en=four * 32, de=four * 32), group="nature", kind="moving",
            colours=[dict(position=round(.1001 + i / 10000, 4), hue=719.9999, sat=99.9999) for i in range(8)], tempo=3600,
            bri=100, transition=100, plays="pingpong", direction="reverse",
            season={"from": "9999-12-30", "to": "9999-12-31"}, edited=False)
        value.update(library_revision=MAX_REVISION, library_pending=False, programs=[entry] * 63, hidden_programs=[])
        sample = dict(hue=359.9, sat=99.999999)
        last = dict(at=TIME_MAX, reason="shutdown", look="default")
        favs = [dict(id=str(i), name=four * 32, colour=dict(hue=719.9999, sat=99.9999)) for i in range(1, 7)]
        for e in value["lights"]:
            e["id"], e["name"] = "x" * 24, four * 64
            if e["kind"] == "pendant":
                e["devices"] = [{"z2m": four * 128}] * 2
            else:
                e["kind"] = "hue-area"
                e["adapter"] = "lametric-sky"
            e["state"], e["mode"] = "listed-only", "home-assistant"
            e.update(paired=False, reachable=False, house_enabled=False)
            e["connection"] = dict(active="home-assistant", fallback=False, reason="direct-unavailable", checked_at=TIME_MAX,
                direct_paired=False, ha_bound=False, ha_available=False, blocked="device-unreachable")
            e["capabilities"] = dict(on_off=False, colour=False, effects=False, spatial=False, brightness=False, pairing="power-button", transport="hue-entertainment-v2")
            e["layout"] = dict(status="unavailable", observed_at=TIME_MAX, revision="f" * 64, reason="orientation-unconfirmed")
            e["effects"] = dict(e["layout"], reason="device-unreachable", count=512)
            p = e["playback"]
            p.update(running=False, started_at=TIME_MAX, ends_at=TIME_MAX, last_end=last, favourites=favs, chosen="6")
            p["settings"] = dict(light="x" * 24, program="x" * 24, round=3600, brightness=100, offset=359,
                duration=1440, end="default", transition=100, plays="pingpong", direction="reverse")
            sent = {k: v for k, v in p["settings"].items() if k not in ("light", "duration", "end")}
            if e["kind"] == "pendant":
                sent.update(up=sample, down=sample)
                p.update(mqtt="disconnected", lamps=dict(up="unknown", down="unknown"))
            else:
                p["playing"] = "effect"
                sent.update(frame="f" * 64, at=TIME_MAX, route="home-assistant", confirmation="response",
                            effect=dict(id="\\" * 128, name="\\" * 96))
            p["now"] = dict(phase=.9999, interval=3599.9999, sent=sent)
        if lights is not None:
            value["lights"] = [value["lights"][0]] + [deepcopy(value["lights"][-1])] * (lights - 1)
        value.update(deepcopy(value["lights"][0]["playback"]))
        # Counting does not itself enforce the response bound.
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode())

    def _freeze(self, light, at):
        p = self.playbacks[light]
        p["now"]["phase"] = self.phase(light, at)
        self.phase_at[light] = at.mono

    def clear(self, light, at, reason="user", look="none", *, detach=True):
        if detach:
            if reason == "timer":
                self.house.ended(light, self.generations[light], reason)
            else:
                self.house.detach(light)
        self._freeze(light, at)
        p = self.playbacks[light]
        p.update(running=False, started_at=None, ends_at=None, last_end=dict(at=at.wall, reason=reason, look=look))
        if light != "pendant":
            p["playing"] = None
        p["now"].update(sent=None, interval=None)
        self.generations[light] += 1
        self.run_epochs[light] += 1
        self.intents.pop(light, None)
        # Adapter snapshots must be invalidated at the same generation boundary.
        self.local_result(self.registry.get(light).adapter.cancel())

    def preflight(self, light, *, effect=None, scene=None, stop=False, at=None, owner_intent=False, keep_look=False):
        at = at or self.clock()
        entry = self.registry.require_control(light)
        adapter = entry.adapter
        if not stop and callable(getattr(adapter, "check_start", None)):
            if keep_look and callable(getattr(adapter, "drop_start_look", None)):
                adapter.check_start(drop_look=False)  # A13: drop only once accepted
            else:
                adapter.check_start()
        truth = self._truth(light, at=at)
        if owner_intent and callable(getattr(adapter, "owner_intent_truth", None)):
            truth = adapter.owner_intent_truth(at=at)
        if truth.state != "ready":
            word = truth.connection["blocked"] or "device-unreachable"
            if word == "device-unreachable" and light == "pendant" and adapter.config.mode == "direct":
                word = "mqtt-disconnected"
            raise AdapterError(word)
        caps = adapter.capabilities(at=at)
        if stop:
            if not caps.on_off:
                raise AdapterError("unsupported")
            return
        recipe = self.recipe(light, scene) if scene else None
        if recipe and recipe.get("source") == "effect":
            effect = recipe["effect"]
        if effect is not None:
            detail = self._effects(light, at)
            if detail.status == "unsupported" or detail.reason == "size-limit":
                raise AdapterError("unsupported")
            # A stale current is independent of a fresh list. Reference exposes
            # its separate list validator; production adapters provide equivalent.
            valid_list = adapter.effect_list_valid(at=at)
            if not valid_list:
                raise AdapterError("cache-stale")
            if effect not in {item.id for item in detail.items}:
                raise AdapterError("unsupported" if scene else "bad-request")
        elif not caps.colour:
            raise AdapterError("unsupported")
        elif light != "pendant" and truth.connection["active"] == "direct":
            layout = self._layout(light, at)
            if layout.reason == "size-limit":
                raise AdapterError("layout-size-limit")
            if layout.status == "unsupported" or layout.reason in ("orientation-unconfirmed", "invalid-layout"):
                raise AdapterError("unsupported")
            if layout.status != "ready":
                raise AdapterError("cache-stale")
            if not caps.spatial:
                raise AdapterError("unsupported")

    def begin(self, light, at, *, scene=None, effect=None, mapped=False, phase=None, settings=None, deadline=None):
        # Stage a candidate. Definite refusals must preserve phase, generation,
        # pending intents, frame and house ownership exactly as before.
        p = deepcopy(self.playbacks[light])
        previous_settings = deepcopy(p["settings"])
        p["now"]["phase"] = self.phase(light, at)
        if settings is not None:
            p["settings"] = deepcopy(settings)
        if scene is not None:
            p["settings"]["program"] = scene
        if phase is not None:
            p["now"]["phase"] = phase
        p.update(running=True, started_at=at.wall, last_end=p["last_end"],
                 ends_at=at.wall + p["settings"]["duration"] * 60 if p["settings"]["duration"] else None)
        p["now"].update(sent=None, interval=None)
        adapter = self.registry.get(light).adapter
        if light != "pendant":
            p["playing"] = "scene" if effect is None or mapped else "effect"
        if effect:
            settings = PlaySettings(**{key: p["settings"][key] for key in PlaySettings.__dataclass_fields__})
            frame = self.dispatch(light, lambda context: adapter.play_effect(effect, settings, context=context),
                                  deadline=deadline).frame
            if frame is None:
                raise AdapterError("internal")
            if mapped:
                frame["sent"]["program"] = p["settings"]["program"]
                from .adapters.base import revision
                frame["sent"].pop("frame")
                frame["sent"]["frame"] = revision(frame)
                self.local_result(adapter.publish_frame(frame, context=self.context(light, deadline)))
            p["now"]["sent"] = frame["sent"]
        else:
            self.local_result(adapter.clear_frame())
        # A settings slider may save during I/O. It does not supersede a play
        # press, and completion must retain those newer saved settings.
        for key, value in self.playbacks[light]["settings"].items():
            if value != previous_settings[key]:
                p["settings"][key] = value
        p["ends_at"] = at.wall + p["settings"]["duration"] * 60 if p["settings"]["duration"] else None
        self.house.detach(light)
        self.playbacks[light] = p
        self.phase_at[light] = at.mono
        self.generations[light] += 1
        self.run_epochs[light] += 1
        self.intents.pop(light, None)
        if not effect:
            self._queue_scene(light, at, owner_intent=True)

    def context(self, light, deadline=None, *, pairing=False):
        # Pairing can acquire an active route by validating its authority.
        # It still fences a changed configured mode or playback generation.
        generation = self.generations[light]
        adapter = self.registry.get(light).adapter
        mode = adapter.config.mode
        route = self._truth(light).connection["active"]
        return DispatchContext(self.clock().mono + 2 if deadline is None else deadline,
            lambda: self.generations[light] == generation and (
                adapter.config.mode == mode if pairing else self._truth(light).connection["active"] == route))

    def dispatch(self, light, command, *, deadline=None, pairing=False):
        """Never hold the snapshot lock across a transport call or its waits.

        Adapters fence their own callbacks; the controller also refuses to
        publish a completion over a newer generation or selected route.
        """
        generation = self.generations[light]
        if light in self.restored_ha_unbound:
            raise AdapterError(self._truth(light).connection["blocked"] or "ha-unbound")
        context = self.context(light, deadline, pairing=pairing)
        self.dispatching.add(light)
        self.lock.release()
        try:
            result = command(context)
        finally:
            self.lock.acquire()
            self.dispatching.discard(light)
        if not isinstance(result, DispatchResult):
            raise AdapterError("internal")
        if result.cancelled and result.error and generation == self.generations[light]:
            reason = result.error or "cache-stale"
            self.fail_playback(light, reason)
        if result.error:
            raise AdapterError(result.error)
        if not context.is_current():
            raise AdapterError("deadline-exceeded")
        return result

    def fail_playback(self, light, reason):
        """Report failure before invalidation, preserving detached history."""
        intent = Intent(light, self.generations[light], self.house.run, "start",
            self._truth(light).connection["active"], self.clock(),
            self.phase(light, self.clock()), deepcopy(self.playbacks[light]["settings"]))
        self.house.failed(intent, self.house._runtime_reason(AdapterError(reason)))
        if self.playbacks[light]["running"]:
            self.clear(light, self.clock(), "user", detach=False)

    def collect_house_intents(self, *, deadline=None, light=None):
        deadline = self.clock().mono + 2 if deadline is None else deadline
        failures = {}
        intents = self.house.take_intents()
        if light is not None:
            self.house.intents.extend(intent for intent in intents if intent.light != light)
            intents = [intent for intent in intents if intent.light == light]
        for intent in intents:
            light = intent.light
            if self.generations[light] != intent.generation:
                continue
            adapter = self.registry.get(light).adapter
            try:
                decision = self.house.dispatch_ready(intent, deadline=deadline)
                if decision is DispatchDecision.DEFERRED:
                    self.house.intents.append(intent)  # stays due, never relabel a good cache
                    continue
                if decision is not DispatchDecision.READY:
                    member = next((m for m in self.house.status()["members"] if m["light"] == light), None)
                    if member and member["state"] == "failed":
                        failures[light] = member["reason"]
                    continue
                if intent.operation == "look":
                    options = ({"owner_intent": True}
                               if "owner_intent" in inspect.signature(adapter.set_power).parameters else {})
                    options.update(self.look_brightness(light) or dict(brightness=intent.power_brightness))
                    self.dispatch(light, lambda context: adapter.set_power(intent.look == "default",
                        colour=intent.colour,
                        transition=intent.power_transition, stop=True, **options, context=context), deadline=deadline)
                elif intent.target["source"] == "effect":
                    settings = self.play_settings(light)
                    result = self.dispatch(light, lambda context: adapter.play_effect(
                        intent.target["effect"], settings, context=context), deadline=deadline)
                    frame = result.frame
                    if frame is None:
                        raise AdapterError("internal")
                    frame["sent"]["program"] = intent.settings["program"]
                    from .adapters.base import revision
                    frame["sent"].pop("frame")
                    frame["sent"]["frame"] = revision(frame)
                    self.local_result(adapter.publish_frame(frame, context=self.context(light, deadline)))
                    self.playbacks[light]["now"]["sent"] = frame["sent"]
                else:
                    self._invalidate_frame(light, continuing=intent.operation == "replan")
                    self._queue_scene(light, intent.at)
            except AdapterError as error:
                reason = "device-unreachable" if error.word == "deadline-exceeded" else self.house._runtime_reason(error)
                self.house.failed(intent, reason)
                failures[light] = reason
        return failures

    def house_action(self, path, value, *, deadline):
        reply = (self.house.start if path.endswith("start") else self.house.stop)(value, deadline=deadline)
        failures = self.collect_house_intents(deadline=deadline)
        results = reply.body["results"]
        for result in results:
            if result["light"] in failures:
                result.update(outcome="refused", reason=failures[result["light"]])
        return self.house._reply(results).status, dict(contract_version=3, status=self.house.status(), results=results)

    def _invalidate_frame(self, light, *, cancel=False, continuing=False, check=True):
        adapter = self.registry.get(light).adapter
        handoff = getattr(adapter, "frame_handoff", None)
        if continuing and callable(handoff):
            result = handoff(cancel=cancel)
        else:
            result = adapter.cancel() if cancel else adapter.clear_frame()
        if check:
            self.local_result(result)

    def _queue_scene(self, light, at, *, owner_intent=False):
        p = self.playbacks[light]
        self.intents[light] = dict(light=light, generation=self.generations[light],
            settings=deepcopy(p["settings"]), recipe=deepcopy(self.recipe(light, p["settings"]["program"])),
            phase=self.phase(light, at), at=at.mono,
            route=self._truth(light, at=at).connection["active"],
            layout_revision=self._layout(light, at).revision, owner_intent=owner_intent)

    def take_intents(self):
        """Engine seam: latest accepted unsent scene per light, in status order.

        The shared engine must check generation/route/guards at dispatch and at
        completion, use the inherited evaluator and its rate-limited queues, and
        publish only complete same-generation frames. Reading this queue is not
        a device handoff or a receipt. No automatic replay is supplied here.
        """
        with self.lock:
            self.collect_house_intents()
            for lid in self.house.ids:
                if self.house._owned(lid) and lid in self.intents:
                    if self._layout(lid, self.clock()).revision != self.intents[lid]["layout_revision"]:
                        self.house.replan(lid)
            self.collect_house_intents()
            result = [deepcopy(self.intents[lid]) for lid in self.playbacks if lid in self.intents]
            self.intents.clear()
            return result

    def play_settings(self, light):
        settings = self.playbacks[light]["settings"]
        return PlaySettings(**{key: settings[key] for key in PlaySettings.__dataclass_fields__})

    def look_brightness(self, light):
        adapter = self.registry.get(light).adapter
        if light in self.restored_ha_unbound or not adapter.capabilities(at=self.clock()).brightness:
            return {}
        percent = self.playbacks[light]["settings"]["brightness"]
        options = dict(brightness=max(1, round(percent * 254 / 100)))
        if "brightness_percent" in inspect.signature(adapter.set_power).parameters:
            options["brightness_percent"] = percent
        return options

    def update_effect_brightness(self, light, *, deadline=None):
        p = self.playbacks[light]
        sent = p["now"]["sent"]
        if (not p["running"] or not sent or not sent.get("effect")
                or sent["brightness"] == p["settings"]["brightness"]):
            return
        adapter = self.registry.get(light).adapter
        settings = self.play_settings(light)
        generation = self.generations[light]
        try:
            frame = self.dispatch(light, lambda context: adapter.update_brightness(
                settings, context=context), deadline=deadline).frame
            if frame is None:
                raise AdapterError("internal")
            if sent["program"] is not None:
                frame["sent"]["program"] = sent["program"]
                from .adapters.base import revision
                frame["sent"].pop("frame")
                frame["sent"]["frame"] = revision(frame)
                self.local_result(adapter.publish_frame(frame, context=self.context(light, deadline)))
            p["now"]["sent"] = frame["sent"]
        except AdapterError as error:
            if self.generations[light] == generation:
                self.fail_playback(light, error.word)

    @staticmethod
    def _expect_playback(value):
        """A13: the validated optional expect_playback tuple, or None if absent."""
        if "expect_playback" not in value:
            return None
        expect = value["expect_playback"]
        playing = expect.get("playing") if type(expect) is dict else None
        if (type(expect) is not dict or expect.keys() != {"running", "playing", "program"}
                or type(expect["running"]) is not bool
                or not (playing is None or type(playing) is str and playing in ("scene", "effect"))
                or not identifier(expect["program"])
                or expect["running"] != (playing is not None)):
            raise AdapterError("bad-request")
        return expect["running"], playing, expect["program"]

    def _playback_tuple(self, light):
        """A13 compared tuple on local state; the pendant's playing is derived."""
        p = self.playbacks[light]
        playing = ("scene" if p["running"] else None) if light == "pendant" else p["playing"]
        return p["running"], playing, p["settings"]["program"]

    def _compare_playback(self, light, expect):
        if expect is not None and self._playback_tuple(light) != expect:
            raise AdapterError("stale")

    def _settle_ends(self, at):
        """A13 hook, called with self.lock held: apply, without I/O or releasing
        the lock, every timer end due at `at` and every foreign end already
        received. The base controller owns neither source; hosts that do
        install settle_ends (fake) or override this method (runtime)."""
        if self.settle_ends is not None:
            self.settle_ends(at)

    def _accept_playback(self, light, expect, *, drop_look=True):
        """A13 final, I/O-free acceptance step; the caller holds self.lock.

        It runs in the critical section that commits the Start, or immediately
        before a prepared refusal is returned, so a mismatch wins. Ends applied
        here keep their normal effects whatever the outcome. Transport closes
        they request are deferred until the request releases the lock. Only a
        matching Start then supersedes older waiters and drops a pending look,
        as an unconditional Start does at those points. Returns the acceptance
        moment, or None without an expectation.
        """
        if expect is None:
            return None
        at = self.clock()
        with deferred_close(getattr(self._a13, "closes", None)):
            self._settle_ends(at)
        self._compare_playback(light, expect)
        self._promote_waiter()
        drop = getattr(self.registry.get(light).adapter, "drop_start_look", None)
        if drop_look and callable(drop):
            drop()
        return at

    def _promote_waiter(self):
        """A13: a provisional waiter that matched now supersedes older waiters."""
        waiter = getattr(self._a13, "waiter", None)
        if waiter is None:
            return
        state, ticket = waiter
        with self.waiter_lock:
            state["output"] = max(state["output"], ticket)
        with self.waiter_changed:
            self.waiter_changed.notify_all()

    def _conditional_start(self, light, expect, at, deadline):
        """A13 Start after admission, under self.lock and the controller permit."""
        p = self.playbacks[light]
        try:
            self.scene(p["settings"]["program"], visible=True)
        except AdapterError:
            # A mismatch wins over the hidden-selection 400; an equal hidden
            # selection keeps it. No look is dropped on this path.
            self._accept_playback(light, expect, drop_look=False)
            raise
        held = None
        try:
            self.preflight(light, scene=p["settings"]["program"], at=at, owner_intent=True, keep_look=True)
            self._check_deadline(deadline - A13_RESERVE_SECONDS)
        except AdapterError as refusal:
            if refusal.word not in CONTROL_ERRORS:
                raise
            held = refusal
        accepted = self._accept_playback(light, expect)  # final step: a mismatch wins over set C
        if held is not None:
            raise held
        self._check_deadline(deadline)  # never commit past the original deadline
        recipe = self.recipe(light, self.playbacks[light]["settings"]["program"])
        if recipe.get("effect") is None:
            self.begin(light, accepted, mapped=True, deadline=deadline)
        else:
            self._begin_committed_effect(light, accepted, recipe["effect"], deadline)
        if self.house:
            self.house.detach(light)
        return 200, self.status(at=accepted)

    def _begin_committed_effect(self, light, at, effect, deadline):
        """A13 mapped-effect Start: commit first, then dispatch under its fences.

        Generation, lease, playback and run epoch commit with the acceptance,
        under the same lock. The effect is then sent against that committed
        generation, outside the lock and untracked by `dispatching`, so any
        later settings, library, Stop or end commit supersedes it normally.
        """
        adapter = self.registry.get(light).adapter
        p = deepcopy(self.playbacks[light])
        p["now"]["phase"] = self.phase(light, at)
        p.update(running=True, started_at=at.wall, playing="scene",
                 ends_at=at.wall + p["settings"]["duration"] * 60 if p["settings"]["duration"] else None)
        p["now"].update(sent=None, interval=None)
        self.house.detach(light)
        self.playbacks[light] = p
        self.phase_at[light] = at.mono
        self.generations[light] += 1
        self.run_epochs[light] += 1
        self.intents.pop(light, None)
        generation, program, settings = self.generations[light], p["settings"]["program"], self.play_settings(light)
        context = self.context(light, deadline)
        self.lock.release()
        try:
            result = adapter.play_effect(effect, settings, context=context)
        finally:
            self.lock.acquire()
        if self.generations[light] != generation:
            return  # superseded after acceptance; the accepted Start stands
        try:
            if not isinstance(result, DispatchResult):
                raise AdapterError("internal")
            if result.error:
                raise AdapterError(result.error)
            if not context.is_current() or result.frame is None:
                raise AdapterError("deadline-exceeded" if result.frame is not None else "internal")
            frame = result.frame
            frame["sent"]["program"] = program
            from .adapters.base import revision
            frame["sent"].pop("frame")
            frame["sent"]["frame"] = revision(frame)
            self.local_result(adapter.publish_frame(frame, context=self.context(light, deadline)))
            self.playbacks[light]["now"]["sent"] = frame["sent"]
        except AdapterError as error:
            if self.generations[light] == generation:
                self.fail_playback(light, error.word)
            raise

    def _check_deadline(self, deadline, *, library=False):
        if self.clock().mono >= deadline:
            raise AdapterError("persistence-failed" if library else "deadline-exceeded")

    @contextmanager
    def _permit(self, permit, deadline, *, library=False):
        if not permit.acquire(timeout=max(0, deadline - self.clock().mono)):
            raise AdapterError("persistence-failed" if library else "deadline-exceeded")
        try:
            self._check_deadline(deadline, library=library)
            yield
        finally:
            permit.release()

    def _action_owners(self, path, value):
        if path in LIBRARY_ROUTES or path == "/api/settings":
            return set()
        if path.startswith("/api/house/"):
            if path.endswith("stop"):
                lights = [lid for lid in self.house.ids if self.house._owned(lid)]
            else:
                view = self.house_library()
                program = value.get("program")
                exclude = value.get("exclude", [])
                if not isinstance(program, str) or not isinstance(exclude, list):
                    raise AdapterError("bad-request")
                targets = view.targets.get(program, {})
                lights = [lid for lid in self.house.ids if lid in targets
                          and view.participation.get(lid, False) and lid not in exclude
                          and not self.registry.get(lid).config.adapter.listed_only]
        else:
            light = value.get("light", "pendant")
            self.registry.require_control(light)
            lights = [light]
        return {self.registry.get(lid).config.adapter.credential_owner for lid in lights}

    @contextmanager
    def _controller_permit(self, owner, deadline, *, look=False, provisional=False):
        """Coalesce unsent single-light presses; latest look keeps priority.

        A13: a provisional (conditional Start) waiter supersedes nobody until
        its final comparison matches (_promote_waiter); a newer waiter still
        supersedes it.
        """
        permit = self.controller_permits[owner]
        with self.waiter_lock:
            self.waiter_sequence += 1
            ticket = self.waiter_sequence
            state = self.controller_waiters.setdefault(owner, dict(output=0, look=0, pending_look=0))
            if not provisional:
                state["output"] = ticket
            if look:
                state["look"] = state["pending_look"] = ticket

        def superseded():
            return state["output"] > ticket if provisional else ticket != state["look" if look else "output"]
        with self.waiter_changed:
            self.waiter_changed.notify_all()
        acquired = False
        expires = monotonic() + max(0, deadline - self.clock().mono)
        try:
            while not acquired:
                self._check_deadline(deadline)
                if monotonic() >= expires:
                    raise AdapterError("deadline-exceeded")
                with self.waiter_lock:
                    if superseded():
                        raise AdapterError("deadline-exceeded")
                    priority = look or not state["pending_look"]
                if priority:
                    acquired = permit.acquire(timeout=max(0, min(.05, expires - monotonic(), deadline - self.clock().mono)))
                    if acquired:
                        with self.waiter_lock:
                            if not look and state["pending_look"]:
                                permit.release()
                                acquired = False
                else:
                    # The pending look owns the next opportunity. A bounded
                    # wait on its completion does not hold a snapshot lock.
                    with self.waiter_changed:
                        self.waiter_changed.wait(.05)
            with self.waiter_lock:
                if superseded():
                    raise AdapterError("deadline-exceeded")
            self._check_deadline(deadline)
            previous = getattr(self._a13, "waiter", None)
            self._a13.waiter = (state, ticket) if provisional else None
            try:
                yield
            finally:
                self._a13.waiter = previous
        finally:
            with self.waiter_lock:
                if look and state["pending_look"] == ticket:
                    state["pending_look"] = 0
            if acquired:
                permit.release()
            with self.waiter_changed:
                self.waiter_changed.notify_all()

    @contextmanager
    def _actions(self, path, value, deadline, *, provisional=False):
        # House run publication is ordered, but only its eligible controllers
        # are held during dispatch. A library transaction never takes these.
        with ExitStack() as house:
            if path.startswith("/api/house/"):
                house.enter_context(self._permit(self.house_permit, deadline))
            while True:
                with self._permit(self.lock, deadline, library=path in LIBRARY_ROUTES):
                    owners = self._action_owners(path, value)
                with ExitStack() as controllers:
                    for owner in sorted(owners):
                        if path in ("/api/start", "/api/stop", "/api/effects/play"):
                            controllers.enter_context(self._controller_permit(owner, deadline, look=path == "/api/stop",
                                                                              provisional=provisional))
                        else:
                            controllers.enter_context(self._permit(self.controller_permits[owner], deadline))
                    with self._permit(self.lock, deadline, library=path in LIBRARY_ROUTES):
                        if not self._action_owners(path, value) <= owners:
                            continue  # committed participation/targets changed while waiting
                        yield
                        return

    def handle(self, request):
        """Return the action's committed snapshot, before queued engine work.

        A POST status reflects controller/library publication by that action;
        it does not promise a receipt for output queued for the engine. Hosts
        must preserve this response even if they run the engine before sending
        it. A later GET can observe that subsequent dispatch.
        """
        path, method = request.get("path", ""), request.get("method", "")
        previous, closes = getattr(self._a13, "closes", None), []
        self._a13.closes = closes
        try:
            return self._handle_reply(request, path, method)
        finally:
            self._a13.closes = previous
            # A13: transport closes detached by a final step, now outside the lock.
            for close in closes:
                try:
                    close()
                except Exception:
                    pass

    def _handle_reply(self, request, path, method):
        try:
            code, value = self._handle(request)
            received = request.get("received_at")
            if method == "GET" and received is not None and type(received) in (int, float):
                self._check_deadline(received + 3)
            encode_response(value)
            return code, public_times(value)
        except AdapterError as exc:
            word = exc.word if self._error_allowed(path, method, exc.word) else "internal"
            return AdapterError(word).status, {"error": word}
        except Exception:
            return 500, {"error": "internal"}

    def _error_allowed(self, path, method, word):
        if word in {"bad-request", "size-limit", "internal"}:
            return True
        if method == "GET":
            return word == "deadline-exceeded" or word == "unsupported" and path == "/api/lights/pendant/frame"
        if word == "stale":
            return True
        if path in ("/api/house/start", "/api/house/stop"):
            return word == "deadline-exceeded"
        if path in ("/api/start", "/api/stop", "/api/effects/play", "/api/lights/participation"):
            return (word in CONTROL_ERRORS and (word != "layout-size-limit" or path in ("/api/start", "/api/lights/participation"))
                    or path.endswith("participation") and word == "persistence-failed")
        if path == "/api/pairing/start":
            return word in {"listed-only", "unsupported", "ha-unbound", "needs-secret", "device-unreachable", "not-paired", "deadline-exceeded"}
        if path == "/api/settings":
            return word in {"listed-only", "unsupported"}
        if path in LIBRARY_ROUTES:
            return word == "persistence-failed" or word == "listed-only" and path in {
                "/api/favourites", "/api/chosen", "/api/lights/layout", "/api/lights/connection"} or word in {"unsupported", "ha-unbound"} and path in {"/api/lights/layout", "/api/lights/connection"}
        return False

    def _boundary(self, request):
        if self.request_boundary is None:
            try:
                if not ipaddress.ip_address(request.get("peer", "")).is_loopback:
                    return False
            except ValueError:
                return False
        headers = request.get("headers", [])
        if not isinstance(headers, (tuple, list)):
            return False
        grouped = {}
        for pair in headers:
            if not isinstance(pair, (tuple, list)) or len(pair) != 2 or not all(isinstance(v, str) for v in pair):
                return False
            key, value = pair
            grouped.setdefault(key.lower(), []).append(value)
        if self.request_boundary is not None:
            message = Message()
            for key, value in headers:
                message[key] = value
            return grouped if self.request_boundary(request.get("peer", ""), message) else False
        hosts = grouped.get("host", [])
        return (len(hosts) == 1 and hosts[0].lower() in self.allowed_hosts
                and grouped.get("origin", []) in ([], ["http://" + hosts[0].lower()])
                and grouped.get("sec-fetch-site", []) in ([], ["none"], ["same-origin"])
                and grouped)

    @contextmanager
    def _a13_lock(self, deadline):
        """State lock for a conditional Start, without the entry deadline check."""
        if not self.lock.acquire(timeout=max(0, deadline - self.clock().mono)):
            raise AdapterError("deadline-exceeded")
        try:
            yield
        finally:
            self.lock.release()

    def _handle(self, request):
        method, path = request.get("method"), request.get("path")
        headers = self._boundary(request)
        if not headers or method == "OPTIONS":
            return 403, {"error": "bad-request"}
        if method not in ("GET", "POST"):
            return 501, {"error": "bad-request"}
        if not isinstance(path, str) or "?" in path or "#" in path:
            raise AdapterError("bad-request")
        detail = DETAIL.fullmatch(path)
        if (method == "POST" and path not in POST_ROUTES
                or method == "GET" and path not in ("/api/status", "/api/house/status") and not detail):
            return 404, {"error": "bad-request"}
        at = self.clock()
        received = request.get("received_at", at.mono)
        if type(received) not in (int, float) or not math.isfinite(received) or received > at.mono:
            raise AdapterError("bad-request")
        deadline = received + 3
        if method == "GET":
            with self._permit(self.lock, deadline):
                if path == "/api/status":
                    return 200, self.status(at=at)
                if path == "/api/house/status":
                    return 200, self.house.status()
                lid, surface, sid, _ = detail.groups()
                if sid:
                    self.scene(sid)
                    view = self._view()
                    return 200, dict(contract_version=3, library_revision=view["library_revision"],
                        library_pending=view["library_pending"], id=sid, targets=view["scene_targets"][sid])
                adapter = self.registry.get(lid).adapter
                if surface == "layout":
                    return 200, self._layout(lid, at).envelope(lid)
                if surface == "effects":
                    return 200, self._effects(lid, at).envelope(lid)
                return 200, adapter.read_frame()
        if headers.get("x-farbspiel", []) != ["1"]:
            return 403, {"error": "bad-request"}
        lengths, limit = headers.get("content-length", []), body_limit(path)
        if (headers.get("content-type", []) != ["application/json"] or "transfer-encoding" in headers
                or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1," + ("5" if limit == 16384 else "4") + "}", lengths[0])):
            raise AdapterError("bad-request")
        if int(lengths[0]) > limit:
            raise AdapterError("size-limit")
        body = request.get("body", b"")
        if not isinstance(body, bytes) or len(body) != int(lengths[0]):
            raise AdapterError("bad-request")
        value = parse_body(body, limit=limit, empty=path == "/api/start")
        operation = parse_operation(headers.get("x-farbspiel-op", []))
        if path not in INHERITED and operation is None:
            raise AdapterError("bad-request")
        lane = "library" if path in LIBRARY_ROUTES else "settings" if path == "/api/settings" else "play"
        if path == "/api/pairing/start":
            # Unknown light is a semantic refusal after a valid counter.
            lid = value.get("light")
            lane = "pairing:" + (self.registry.get(lid).config.adapter.credential_owner
                if isinstance(lid, str) and lid in self.playbacks else "invalid")
        # Counter consumption has no disk or device work in its critical section.
        # It remains independent of state admission, including refused writes.
        with self.operation_lock:
            self.operations.consume(operation, lane)
        # A13: a conditional Start defers its deadline check past validation and
        # the first compare, so an observable mismatch answers 409, not 503.
        conditional = path == "/api/start" and "expect_playback" in value
        with (self._a13_lock(deadline) if conditional
              else self._permit(self.lock, deadline, library=path in LIBRARY_ROUTES)):
            if not conditional:
                self._check_deadline(deadline, library=path in LIBRARY_ROUTES)
            if "contract_version" not in value:
                self._legacy(path, value)
            elif type(value["contract_version"]) is not int or value["contract_version"] != 3:
                raise AdapterError("bad-request")
            if path in ("/api/start", "/api/effects/play"):
                # Only a valid, eligible intent can supersede an unsent waiter.
                # Repeat these pure checks after admission before dispatch.
                light = value.get("light", "pendant")
                self.registry.require_control(light)
                expect = None
                if path == "/api/effects/play":
                    self._keys(value, {"light", "effect"}, {"light", "effect"})
                    self._effect_id(value["effect"])
                else:
                    self._keys(value, {"light", "expect_playback"})
                    # A13 first compare: after body validation and listed-only,
                    # before the hidden-selection check and set-C preparation.
                    expect = self._expect_playback(value)
                    self._compare_playback(light, expect)
                scene = self.playbacks[light]["settings"]["program"]
                self.scene(scene, visible=True)
                try:
                    if conditional:
                        self._check_deadline(deadline - A13_RESERVE_SECONDS)
                    self.preflight(light, effect=value.get("effect"), scene=scene if path == "/api/start" else None,
                                   owner_intent=path == "/api/start", keep_look=expect is not None)
                except AdapterError as refusal:
                    if refusal.word in CONTROL_ERRORS:
                        self._accept_playback(light, expect)  # a mismatch wins over set C
                    raise
            if path == "/api/stop":
                legacy_stop = "contract_version" not in value
                if legacy_stop:
                    self._legacy(path, value)
                elif type(value["contract_version"]) is not int or value["contract_version"] != 3:
                    raise AdapterError("bad-request")
                self._keys(value, {"light", "look"}, {"look"})
                if value["look"] not in ("warm", "default", "off"):
                    raise AdapterError("bad-request")
                light = value.get("light", "pendant")
                self.registry.require_control(light)
                self.clear(light, self.clock(), "user", "default" if value["look"] == "warm" else value["look"])
        if path in LIBRARY_ROUTES:
            # Serialize staging without retaining the runtime lock across the
            # writer queue, fsync, replace, rebase or deadline wait.
            with self._permit(self.library_permit, deadline, library=True):
                with self._permit(self.lock, deadline, library=True):
                    transaction = self._execute_post(path, value, self.clock(), deadline)
                self.library.transact(transaction.candidate, expect=value.get("expect"),
                    deadline=deadline, clock=self.clock, transaction=transaction)
                return transaction.response
        # Never wait for controller/transport admission with the state lock held.
        admitted = False
        try:
            with self._actions(path, value, deadline - A13_RESERVE_SECONDS if conditional else deadline,
                               provisional=conditional):
                admitted = True
                # Build the response under the action's state lock, before a host
                # can drain queued work. Do not rebuild status after releasing it.
                return self._execute_post(path, value, at, deadline)
        except AdapterError as refusal:
            # A13: an admission refusal (controller wait, coalescing, deadline)
            # is a set-C refusal prepared before the final step; a mismatch
            # still wins. The lock wait uses the reserved rest of the original
            # deadline; no permit or other lock is held here.
            if (admitted or not conditional or refusal.word not in CONTROL_ERRORS
                    or not self.lock.acquire(timeout=max(0, deadline - self.clock().mono))):
                raise
            try:
                self._accept_playback(value.get("light", "pendant"), self._expect_playback(value))
            finally:
                self.lock.release()
            raise

    def _execute_post(self, path, value, at, deadline):
        self._check_deadline(deadline, library=path in LIBRARY_ROUTES)
        legacy = "contract_version" not in value
        if not legacy and (type(value["contract_version"]) is not int or value["contract_version"] != 3):
            raise AdapterError("bad-request")
        if legacy:
            self._legacy(path, value)
        if path in LIBRARY_ROUTES or path == "/api/house/start":
            if "expect" in value and not integer(value["expect"], 0, MAX_REVISION):
                raise AdapterError("bad-request")
            if "expect" in value and value["expect"] != self._view()["library_revision"]:
                raise AdapterError("stale")
        if path in LIBRARY_ROUTES:
            return self._library(path, value, at, deadline)
        if path.startswith("/api/house/"):
            allowed = {"program", "exclude"} if path.endswith("start") else {"look"}
            self._keys(value, allowed, {"program"} if path.endswith("start") else {"look"}, expect=path.endswith("start"))
            if not self.house:
                raise AdapterError("internal")
            return self.house_action(path, value, deadline=deadline)
        return self._press(path, value, at, legacy, deadline)

    def _keys(self, value, allowed, required=(), *, expect=False):
        if value.keys() - (set(allowed) | {"contract_version"} | ({"expect"} if expect else set())) or not set(required) <= value.keys():
            raise AdapterError("bad-request")

    def _legacy(self, path, value):
        if path == "/api/start" and not value:
            return
        if path == "/api/stop" and value.keys() == {"look"} and value["look"] in ("warm", "default", "off"):
            return
        if path == "/api/settings" and value.keys() <= {"program", "round", "brightness", "offset", "duration", "end"}:
            if ("round" in value and not integer(value["round"], 8, 300)
                    or "brightness" in value and not integer(value["brightness"], 5, 100)
                    or "offset" in value and (type(value["offset"]) is not int or value["offset"] not in (0, 90, 180))
                    or "duration" in value and (type(value["duration"]) is not int or value["duration"] not in (0, 15, 30, 60, 120, 180))
                    or "program" in value and own_id(value["program"])):
                raise AdapterError("bad-request")
            return
        raise AdapterError("bad-request")

    def _press(self, path, value, at, legacy, deadline):
        light = value.get("light", "pendant")
        if not isinstance(light, str):
            raise AdapterError("bad-request")
        entry = self.registry.require_control(light)
        p = self.playbacks[light]
        if path == "/api/settings":
            self._keys(value, PLAY_KEYS | {"light"})
            settings = deepcopy(p["settings"])
            if "program" in value:
                recipe = self.recipe(light, self.scene(value["program"], visible=True)["id"])
                if recipe.get("source") == "effect":
                    recipe = self.scene(value["program"])
                settings.update({key: recipe[key] for key in ("transition", "plays", "direction")})
            settings.update({k: v for k, v in value.items() if k in PLAY_KEYS})
            if settings["end"] == "warm":
                settings["end"] = "default"
            if (any(not integer(settings[k], lo, hi) for k, lo, hi in (
                    ("round", 2, 3600), ("brightness", 1, 100), ("offset", 0, 359), ("duration", 0, 1440), ("transition", 0, 100)))
                    or settings["end"] not in ("default", "off") or settings["plays"] not in ("loop", "pingpong")
                    or settings["direction"] not in ("forward", "reverse")):
                raise AdapterError("bad-request")
            previous_program = p["settings"]["program"]
            changed = settings != p["settings"]
            if "brightness" in value and (light in self.restored_ha_unbound
                    or not entry.adapter.capabilities(at=at).brightness):
                raise AdapterError("unsupported")
            brightness_only = "brightness" in value and all(settings[k] == p["settings"][k]
                for k in PLAY_KEYS - {"brightness"})
            if brightness_only:
                p["settings"] = settings
                # A12: keep the run, phase origin, lease and next-frame cadence.
                # The scheduler samples these settings for its next complete batch.
                sent = p["now"]["sent"]
                if p["running"]:
                    try:
                        effect = sent.get("effect", {}).get("id") if sent and sent.get("effect") else None
                        self.preflight(light, effect=effect, scene=None if effect else settings["program"], at=at)
                    except AdapterError:
                        self.clear(light, at, "user")
                        self.house.detach(light)
                        return 200, self.status(at=at)
                self.update_effect_brightness(light, deadline=deadline)
                return 200, self.status(at=at)
            self._freeze(light, at)
            p["settings"] = settings
            if changed and light not in self.dispatching and not self.house._owned(light):
                self.generations[light] += 1
                self.intents.pop(light, None)
            if p["running"]:
                p["ends_at"] = p["started_at"] + settings["duration"] * 60 if settings["duration"] else None
                try:
                    sent = p["now"]["sent"]
                    effect = sent["effect"]["id"] if p.get("playing") == "effect" and sent else None
                    self.preflight(light, effect=effect, scene=None if effect else settings["program"], at=at)
                except AdapterError:
                    self.clear(light, at, "user")
                    if self.house:
                        self.house.detach(light)
                else:
                    if p.get("playing") != "effect" and light not in self.dispatching:
                        if self.house._owned(light) and previous_program == settings["program"]:
                            self.house.replan(light, deadline=deadline)
                            self.collect_house_intents(deadline=deadline)
                        else:
                            self.generations[light] += 1
                            self._queue_scene(light, at)
                if self.house and previous_program != settings["program"]:
                    self.house.detach(light)
            return 200, self.status(at=at)
        if path == "/api/pairing/start":
            self._keys(value, {"light"}, {"light"})
            self._check_deadline(deadline)
            reply = self.dispatch(light, lambda context: entry.adapter.pairing_start(context=context),
                                  deadline=deadline, pairing=True).pairing
            if reply is None:
                raise AdapterError("internal")
            return reply.status, reply.body()
        if path == "/api/stop":
            self._keys(value, {"light", "look"}, {"look"})
            look = "default" if value["look"] == "warm" else value["look"]
            if look not in ("default", "off"):
                raise AdapterError("bad-request")
            self.clear(light, at, "user", look)
            if self.house:
                self.house.detach(light)
            self.preflight(light, stop=True, at=at, owner_intent=True)
            self._check_deadline(deadline)
            prefs = self._playback(light, at)
            colour = prefs["favourites"][int(prefs["chosen"]) - 1]["colour"]
            options = ({"owner_intent": True}
                       if "owner_intent" in inspect.signature(entry.adapter.set_power).parameters else {})
            options.update(self.look_brightness(light))
            self.dispatch(light, lambda context: entry.adapter.set_power(look == "default", colour=colour if look == "default" else None,
                stop=True, **options, context=context), deadline=deadline)
            return 200, self.status(at=at)
        if path == "/api/effects/play":
            self._keys(value, {"light", "effect"}, {"light", "effect"})
            if not identifier(p["settings"]["program"]):
                raise AdapterError("bad-request")
            self.scene(p["settings"]["program"], visible=True)
            self._effect_id(value["effect"])
            self.preflight(light, effect=value["effect"], at=at)
            self._check_deadline(deadline)
            self.begin(light, at, effect=value["effect"], deadline=deadline)
            if self.house:
                self.house.detach(light)
            return 200, self.status(at=at)
        self._keys(value, {"light", "expect_playback"})
        expect = self._expect_playback(value)
        if expect is not None:
            return self._conditional_start(light, expect, at, deadline)
        self.scene(p["settings"]["program"], visible=True)
        self.preflight(light, scene=p["settings"]["program"], at=at, owner_intent=True)
        self._check_deadline(deadline)
        recipe = self.recipe(light, p["settings"]["program"])
        self.begin(light, at, effect=recipe.get("effect"), mapped=True, deadline=deadline)
        if self.house:
            self.house.detach(light)
        return 200, self.status(at=at)

    def _effect_id(self, effect):
        try:
            EffectRef(effect, "Reference")
        except AdapterError:
            raise AdapterError("bad-request") from None

    def _target_valid(self, target):
        if not isinstance(target, dict):
            return False
        if target == {"source": "self"}:
            return True
        if target.keys() == {"source", "effect"} and target["source"] == "effect":
            self._effect_id(target["effect"])
            return True
        return (target.keys() == RECIPE_KEYS | {"source"} and target["source"] == "colours"
                and recipe_valid({k: target[k] for k in RECIPE_KEYS}))

    def _library(self, path, value, at, deadline):
        candidate = self._view()
        before = deepcopy(candidate)
        action, created, repaired = path.rsplit("/", 1)[1], None, None
        overlay = participation = None
        if path.startswith("/api/scenes/") and action in ROOT_ACTIONS:
            required = {"scene"} if action == "create" else {"id", "scene"} if action in ("update", "override") else {"id"}
            self._keys(value, required, required, expect=True)
            if "scene" in value and not scene_valid(value["scene"]):
                raise AdapterError("bad-request")
            if action == "create":
                if sum(own_id(p["id"]) for p in candidate["programs"]) >= 32:
                    raise AdapterError("bad-request")
                # The fake injects a deterministic generator. Production uses
                # random IDs; names never influence identifiers or paths.
                used = {p["id"] for p in candidate["programs"] + candidate["hidden_programs"]}
                for _ in range(64):
                    self._check_deadline(deadline, library=True)
                    generated = self.id_factory()
                    if not own_id(generated):
                        raise AdapterError("internal")
                    if generated not in used:
                        created = generated
                        break
                if created is None:
                    raise AdapterError("internal")
                recipe = value["scene"]
                candidate["programs"].append(dict(id=created, names={k: recipe["name"] for k in ("en", "de")},
                    group="mine", season=None, edited=False, **{k: recipe[k] for k in RECIPE_KEYS}))
                candidate["scene_targets"][created] = {"pendant": {"source": "self"}}
            else:
                sid = value["id"]
                entry = self.scene(sid, view=candidate)
                if (action in ("update", "delete")) != own_id(sid):
                    raise AdapterError("bad-request")
                if action == "delete":
                    candidate["programs"].remove(entry)
                    candidate["scene_targets"].pop(sid)
                    repaired = sid
                elif action in ("update", "override"):
                    recipe = value["scene"]
                    entry.update(names={k: recipe["name"] for k in ("en", "de")}, **{k: recipe[k] for k in RECIPE_KEYS})
                    entry["edited"] = action == "override"
                    if action == "override":
                        candidate.setdefault("builtin_overrides", {})[sid] = deepcopy(recipe)
                elif action == "reset":
                    factory = self.factory
                    original = next((p for p in factory if p["id"] == sid), None)
                    if original is None:
                        raise AdapterError("internal")
                    entry.update(deepcopy(original))
                    candidate.setdefault("builtin_overrides", {}).pop(sid, None)
                    entry["edited"] = candidate["scene_targets"][sid] != {"pendant": {"source": "self"}}
                elif action == "hide" and entry in candidate["programs"]:
                    candidate["programs"].remove(entry)
                    candidate["hidden_programs"].append(entry)
                    order = {p["id"]: i for i, p in enumerate(self.factory)}
                    candidate["hidden_programs"].sort(key=lambda p: order.get(p["id"], 999))
                    repaired = sid
                elif action == "restore" and entry in candidate["hidden_programs"]:
                    candidate["hidden_programs"].remove(entry)
                    candidate["programs"].append(entry)
                    order = {p["id"]: i for i, p in enumerate(self.factory)}
                    candidate["programs"].sort(key=lambda p: order.get(p["id"], 999))
        elif path in ("/api/scenes/targets", "/api/scenes/target"):
            required = {"id", "targets"} if action == "targets" else {"id", "light", "target"}
            self._keys(value, required, required, expect=True)
            entry = self.scene(value["id"], view=candidate)
            old = candidate["scene_targets"][value["id"]]
            targets = deepcopy(value["targets"] if action == "targets" else old)
            if action == "target":
                lid = value["light"]
                if not identifier(lid) or lid not in self.playbacks and lid not in old:
                    raise AdapterError("bad-request")
                if value["target"] is None:
                    targets.pop(lid, None)
                else:
                    targets[lid] = deepcopy(value["target"])
            if (not isinstance(targets, dict) or not 1 <= len(targets) <= 16
                    or targets.get("pendant") != {"source": "self"}
                    or any(not identifier(lid) or not self._target_valid(t) or
                           lid not in self.playbacks and (lid not in old or t != old[lid]) for lid, t in targets.items())):
                raise AdapterError("bad-request")
            replacement = dict(contract_version=3, expect=MAX_REVISION, id=value["id"], targets=targets)
            if len(encode_response(replacement)) > 16384:
                raise AdapterError("size-limit")
            candidate["scene_targets"][value["id"]] = targets
            if not own_id(entry["id"]):
                entry["edited"] = targets != {"pendant": {"source": "self"}} or entry["id"] in candidate.get("builtin_overrides", {})
        else:
            lid = value.get("light", "pendant")
            if not isinstance(lid, str):
                raise AdapterError("bad-request")
            light = self.registry.require_control(lid)
            prefs = candidate["light_states"].setdefault(lid, {})
            if path == "/api/favourites":
                self._keys(value, {"light", "favourites"}, {"favourites"}, expect=True)
                if not favourites_valid(value["favourites"]):
                    raise AdapterError("bad-request")
                prefs["favourites"] = deepcopy(value["favourites"])
            elif path == "/api/chosen":
                self._keys(value, {"light", "chosen"}, {"chosen"}, expect=True)
                if value["chosen"] not in tuple(str(i) for i in range(1, 7)):
                    raise AdapterError("bad-request")
                prefs["chosen"] = value["chosen"]
            elif path == "/api/lights/layout":
                self._keys(value, {"light", "base_revision", "points", "reset"}, {"light", "base_revision"}, expect=True)
                if not self.layouts:
                    raise AdapterError("unsupported")
                self.layouts.stage(self, value, candidate, at)
                overlay = stage_layout_write(value, config=light.adapter.config,
                    library_revision=before["library_revision"], device=light.adapter.read_layout(at=at),
                    overlay=before["layout_overlays"].get(lid))
                if candidate["layout_overlays"].get(lid) != overlay.overlay:
                    raise AdapterError("stale")
            elif path == "/api/lights/connection":
                self._keys(value, {"light", "mode", "fallback"}, {"light", "mode"}, expect=True)
                if value["mode"] not in ("direct", "home-assistant") or "fallback" in value and type(value["fallback"]) is not bool:
                    raise AdapterError("bad-request")
                fallback = value.get("fallback", light.adapter.config.fallback)
                refusal = light.adapter.connection_refusal(mode=value["mode"], fallback=fallback)
                if refusal:
                    raise AdapterError(refusal)
                prefs.update(mode=value["mode"], fallback=fallback)
            else:
                self._keys(value, {"light", "enabled"}, {"light", "enabled"}, expect=True)
                if type(value["enabled"]) is not bool:
                    raise AdapterError("bad-request")
                prefs["house_enabled"] = value["enabled"]
        self._validate_catalogue(candidate)
        if path == "/api/lights/participation":
            participation = self.house.stage_participation(value, deadline=deadline)
        transaction = _LibraryTransaction(self, path, value, before, candidate, at, deadline,
                                          created, repaired, overlay, participation)
        transaction.validate()
        proposed = deepcopy(candidate)
        proposed["library_revision"] += 1
        proposed["library_pending"] = False
        transaction.prepare(proposed)  # full response reservation before staging
        return transaction

    def _library_effects(self, path, value, before, candidate, at, deadline, repaired, participation):
        """Apply to a PRIVATE controller only; adapter effects are recorded."""
        runtime = self.playbacks
        affected = set()
        # Stage no-look selection repairs without touching runtime before commit.
        if repaired:
            replacement = next((p for p in candidate["programs"] if p["id"] == "rainbow"),
                               next(iter(candidate["programs"]), None))
            for lid, p in runtime.items():
                if p["settings"]["program"] == repaired:
                    affected.add(lid)
                    if p["running"]:
                        p["now"]["phase"] = self.phase(lid, at)
                        p["last_end"] = dict(at=at.wall, reason="user", look="none")
                    p.update(running=False, started_at=None, ends_at=None)
                    if lid != "pendant":
                        p["playing"] = None
                    p["now"].update(sent=None, interval=None)
                    if replacement:
                        p["settings"].update(program=replacement["id"], **{k: replacement[k] for k in ("transition", "plays", "direction")})
                elif p["now"]["sent"] and p["now"]["sent"]["program"] == repaired:
                    affected.add(lid)
                    p["now"]["sent"] = None
        if participation is not None:
            prepared = self.house.prepare_participation(participation, deadline=deadline)
            self.house.publish_participation(prepared, library=self.house_library())
        if repaired:
            for lid in affected:
                self.playbacks[lid] = runtime[lid]
                if not runtime[lid]["running"]:
                    self.phase_at[lid] = at.mono
                self.generations[lid] += 1
                self.intents.pop(lid, None)
                if runtime[lid]["now"]["sent"] is None and not self.registry.get(lid).config.adapter.listed_only:
                    self.local_result(self.registry.get(lid).adapter.clear_frame())
            if self.house:
                self.house.scene_unavailable(repaired)
        if path == "/api/lights/connection":
            lid = value["light"]
            adapter = self.registry.get(lid).adapter
            prefs = candidate["light_states"][lid]
            active = self._truth(lid, at=at).connection["active"]
            # A fallback preference or a no-op cannot switch an accepted run.
            # Selecting the already-active fallback as the configured mode also
            # keeps that route and its validated caches.
            route_changed = prefs["mode"] != adapter.config.mode and active != prefs["mode"]
            if route_changed and self.playbacks[lid]["running"]:
                self.clear(lid, at)
                if self.house:
                    self.house.detach(lid)
            self.local_result(adapter.configure_connection(mode=prefs["mode"], fallback=prefs["fallback"]))
            self.restored_ha_unbound.discard(lid)
        if path in ("/api/scenes/targets", "/api/scenes/target"):
            sid = value["id"]
            removed = before["scene_targets"][sid].keys() - candidate["scene_targets"][sid].keys()
            for lid in removed & self.playbacks.keys():
                if self.playbacks[lid]["settings"]["program"] == sid and not self.registry.get(lid).config.adapter.listed_only:
                    self.clear(lid, at)
                    if self.house:
                        self.house.detach(lid)
        if path.startswith("/api/scenes/") and "id" in value and value["id"] in candidate["scene_targets"]:
            sid = value["id"]
            for lid, p in self.playbacks.items():
                if not p["running"] or p["settings"]["program"] != sid or p.get("playing") == "effect":
                    continue
                previous = self.recipe(lid, sid, view=before)
                current = self.recipe(lid, sid, view=candidate)
                if (previous.get("kind"), previous.get("colours"), previous.get("effect")) != (
                        current.get("kind"), current.get("colours"), current.get("effect")):
                    if self.house._owned(lid):
                        self.house.replan(lid, deadline=deadline)
                    else:
                        self.generations[lid] += 1
                        p["now"]["sent"] = None
                        self._invalidate_frame(lid, continuing=True)
                        self._queue_scene(lid, at)
        if path == "/api/lights/layout":
            lid = value["light"]
            if self.house._owned(lid):
                self.house.replan(lid, deadline=deadline)
            elif self.playbacks[lid]["running"]:
                self.generations[lid] += 1
                self._invalidate_frame(lid, cancel=True, continuing=True)
                self._queue_scene(lid, at)

def handle_request(api: APIv3, request: dict):
    return api.handle(request)
