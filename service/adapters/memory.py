"""Deterministic reference adapters, with no sockets, files or real keys.

These are conformance/fake building blocks, not production transports or a v3
HTTP fake. Explicit refresh/button/fault calls stand in for background work.
"""

from copy import deepcopy
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from functools import wraps
import math
import re
from threading import Condition, RLock
from time import monotonic

from .base import (
    AdapterConfig, AdapterError, AdapterSnapshot, Capabilities, ColourFrame, CredentialStore,
    DispatchContext, DispatchRecord, DispatchResult, QuarantineState, ReconciliationSnapshot,
    EffectCurrent, EffectRef, Effects, EffectsCache, Layout, LayoutCache, Moment,
    PairingReply, PlaySettings, RouteObservation, Sample, Support,
    MAX_FRAME_SAMPLES, PAIRING_SECONDS, capabilities, connection_truth,
    require_fits, revision,
)


class _Outcome(Exception):
    def __init__(self, result):
        self.result = result


def _snapshot(method):
    @wraps(method)
    def run(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return run


def _mutation(*, passive=False):
    """Memory-only synchronous admission; production workers use their permits."""
    def decorate(method):
        @wraps(method)
        def run(self, *args, context=None, **kwargs):
            if self.config.listed_only and not passive:
                return self._result("not-sent", error="listed-only")
            cancelled = False
            if method.__name__ == "set_power" and kwargs.get("stop") is True:
                self._cancel_local()  # Stop cancels even if its look/deadline fails
                cancelled = True
            generation, route = self._generation, self.route
            self._components = []
            self._may_have_sent = False
            self._expected_components = 0
            self._context = context
            self._operation_generation, self._operation_route = generation, route
            try:
                self._check(context, generation, route)
                value = method(self, *args, **kwargs)
                if not passive:  # observations check at their own commit boundary
                    self._check(context, generation, route)
                with self._lock:
                    self._check_fence(context, generation, route)
                    frame = value if isinstance(value, dict) else None
                    if frame is not None:
                        self._frame = deepcopy(frame)
                    return self._result("accepted", cancelled=cancelled,
                                        components=tuple(self._components), frame=deepcopy(frame),
                                        pairing=value if isinstance(value, PairingReply) else None)
            except _Outcome as outcome:
                return replace(outcome.result, cancelled=cancelled or outcome.result.cancelled)
            except AdapterError as error:
                components = tuple(self._components)
                # FakeHACore refusals are proven pre-send. Earlier accepted
                # components remain accounted; a late acceptance is not replayed.
                outcome = "not-sent"
                if components:
                    if len(components) == self._expected_components and error.word == "deadline-exceeded":
                        outcome = "accepted"
                    else:
                        outcome, components = "known-partial", components + ("not-sent",)
                if components:
                    self._cancel_local()
                    cancelled = True
                return self._result(outcome, error=error.word, cancelled=cancelled, components=components)
            except Exception:
                # Injected clients are still an exception/redaction boundary.
                # After entering dispatch, unknown failure may have acted.
                if self._may_have_sent:
                    return self._enter_quarantine(tuple(self._components) + ("uncertain",), route=route)
                if self._components:
                    self._cancel_local()
                    complete = len(self._components) == self._expected_components
                    return self._result("accepted" if complete else "known-partial", error="internal",
                                        cancelled=True, components=tuple(self._components) + (() if complete else ("not-sent",)))
                return self._result("not-sent", error="internal", cancelled=cancelled)
        @wraps(method)
        def admitted(self, *args, context=None, **kwargs):
            if self.config.listed_only and not passive:
                return self._result("not-sent", error="listed-only")
            cancelled = method.__name__ == "set_power" and kwargs.get("stop") is True
            if cancelled:
                self._cancel_local()  # before waiting, even if admission expires
            if not isinstance(context, DispatchContext):
                return self._result("not-sent", error="deadline-exceeded", cancelled=cancelled)
            try:
                self._check(context)
            except AdapterError as error:
                return self._result("not-sent", error=error.word, cancelled=cancelled)
            except Exception:
                return self._result("not-sent", error="internal", cancelled=cancelled)
            remaining = max(0, context.deadline - self.clock().mono)
            expires = monotonic() + remaining
            # Stop/looks have bounded priority over newly queued frame work.
            priority = method.__name__ == "set_power"
            output = method.__name__ in ("set_power", "apply_colours", "play_effect")
            with self._admission:
                self._waiter_sequence += 1
                ticket = self._waiter_sequence
                if output:
                    self._latest_output = ticket
                if priority:
                    self._latest_look = self._look_waiters = ticket
                self._admission.notify_all()
                try:
                    while True:
                        obsolete = output and ticket != (self._latest_look if priority else self._latest_output)
                        if obsolete:
                            return self._result("not-sent", error="deadline-exceeded", cancelled=cancelled)
                        if not self._transport_busy and not (self._look_waiters and not priority):
                            break
                        if passive:  # skipped observations stay due in the scheduler
                            return self._result("not-sent", error="deadline-exceeded", cancelled=cancelled)
                        remaining = min(context.deadline - self.clock().mono, expires - monotonic())
                        if remaining <= 0 or context.is_current() is not True:
                            return self._result("not-sent", error="deadline-exceeded", cancelled=cancelled)
                        self._admission.wait(min(remaining, .05))
                    self._transport_busy = True
                finally:
                    if priority and self._look_waiters == ticket:
                        self._look_waiters = 0
                    self._admission.notify_all()
            try:
                return run(self, *args, context=context, **kwargs)
            finally:
                with self._admission:
                    if not self._draining:
                        self._transport_busy = False
                    self._admission.notify_all()
        return admitted
    return decorate


class ManualClock:
    def __init__(self, wall: float = 1000, mono: float = 0):
        self.wall, self.mono = wall, mono

    def __call__(self) -> Moment:
        return Moment(self.wall, self.mono)

    def advance(self, seconds: float) -> None:
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError("invalid advance")
        self.wall += seconds
        self.mono += seconds


@dataclass(frozen=True)
class Capture:
    light: str
    operation: str
    at: float
    points: tuple[str, ...] = ()


@dataclass(frozen=True)
class HACall:
    service: str
    points: tuple[str, ...]
    fields: dict


class HAEntitySubscription:
    """In-memory subscribe_entities consumer; no state is usable before init.

    The private compressed cache models HA's a/c/r and nested +/- attribute
    deltas. Entity IDs are filtered again here, independently of the sender.
    """
    def __init__(self, entities, callback, identity=1):
        self.entities, self.callback = frozenset(entities), callback
        self.identity = identity
        self.states, self.acknowledged, self.ready = {}, False, False
        self.unsubscribe = lambda: None

    def __call__(self):
        self.unsubscribe()
        self.receive({"type": "disconnected"})

    def receive(self, message):
        if message.get("type") == "disconnected":
            self.states, self.acknowledged, self.ready = {}, False, False
            return
        if message.get("id") != self.identity:
            self.ready = False
            raise AdapterError("device-unreachable")
        if message.get("type") == "result":
            self.acknowledged = message.get("success") is True
            self.states, self.ready = {}, False
            if not self.acknowledged:
                raise AdapterError("needs-secret")
            return
        if message.get("type") != "event" or not self.acknowledged:
            raise AdapterError("device-unreachable")
        event = message.get("event", {})
        candidate = deepcopy(self.states)
        changed = set()
        for entity, state in event.get("a", {}).items():
            if entity in self.entities:
                if not isinstance(state.get("s"), str) or not isinstance(state.get("a"), dict):
                    raise AdapterError("device-unreachable")
                candidate[entity] = deepcopy(state)
                changed.add(entity)
        for entity, diff in event.get("c", {}).items():
            if entity not in self.entities:
                continue
            if entity not in candidate:
                self.ready = False
                raise AdapterError("device-unreachable")
            state = candidate[entity]
            for key, value in diff.get("+", {}).items():
                if key in ("a", "c") and isinstance(value, dict):
                    if not isinstance(state.get(key), dict):
                        state[key] = {"id": state[key]} if key == "c" and isinstance(state.get(key), str) else {}
                    state[key].update(deepcopy(value))
                else:
                    state[key] = deepcopy(value)
            for key, removed in diff.get("-", {}).items():
                for attribute in removed:
                    state.get(key, {}).pop(attribute, None)
            changed.add(entity)
        for entity in event.get("r", []):
            if entity in self.entities:
                candidate.pop(entity, None)
                changed.add(entity)
        initial = not self.ready and not self.states
        self.states = candidate
        self.ready = self.entities <= candidate.keys()
        if initial and not self.ready:
            raise AdapterError("device-unreachable")
        for entity in sorted(changed):
            state = candidate.get(entity)
            self.callback(entity, dict(state["a"], state=state["s"]) if state else None)


class FakeHACore:
    """Closed HA call table, explicit binding and locally filtered subscription.

    Entity selectors are private in-process inputs. Capture uses ordinals only.
    Service responses are acceptance only; they do not synthesize state events.
    """

    def __init__(self, entities=("light.reference_0",), guard=None):
        if not 1 <= len(entities) <= 4 or len(set(entities)) != len(entities):
            raise ValueError("invalid binding")
        if any(not re.fullmatch(r"light\.[a-z0-9_]+", entity) for entity in entities):
            raise ValueError("invalid binding")
        if guard is not None and not re.fullmatch(r"binary_sensor\.[a-z0-9_]+", guard):
            raise ValueError("invalid guard")
        self._entities, self._guard = tuple(entities), guard
        self._states = {entity: {"state": "on", "effect": None, "effect_list": ["Reference"]}
                        for entity in entities}
        if guard:
            self._states[guard] = {"state": "off"}
        self._subscriptions = []
        self._subscription_sequence = 0
        self._ws_requests = []
        self.subscription_authorized = True
        self.denied_entities = set()
        self.calls: list[HACall] = []
        self.brightness_supported = True

    def request(self, method, path, body=None):
        if method == "GET" and body is None:
            if path == "/api/":
                return {"ok": True}
            if path == "/api/services":
                return {"light": ["turn_on", "turn_off"]}
            for entity in (*self._entities, self._guard):
                if entity and path == "/api/states/" + entity:
                    return deepcopy(self._states.get(entity, {"state": "unknown"}))
        if method == "POST" and path in ("/api/services/light/turn_on", "/api/services/light/turn_off"):
            return self.call(path.rsplit("/", 1)[1], body)
        raise AdapterError("unsupported")

    def call(self, service: str, data: dict):
        if service not in ("turn_on", "turn_off") or not isinstance(data, dict):
            raise AdapterError("unsupported")
        entities = data.get("entity_id")
        if (not isinstance(entities, list) or not entities or any(not isinstance(e, str) for e in entities)
                or len(set(entities)) != len(entities)
                or any(entity not in self._entities for entity in entities)):
            raise AdapterError("bad-request")
        allowed = {"entity_id", "transition"}
        colours = {"hs_color", "rgb_color", "color_temp_kelvin", "effect"}
        if service == "turn_on":
            allowed |= colours | {"brightness_pct"}
        if data.keys() - allowed or len(data.keys() & colours) > 1:
            raise AdapterError("bad-request")
        if "brightness_pct" in data and not _number(data["brightness_pct"], 0, 100):
            raise AdapterError("bad-request")
        if "transition" in data and not _number(data["transition"], 0, 3600):
            raise AdapterError("bad-request")
        if "effect" in data and (not isinstance(data["effect"], str)
                                 or any(data["effect"] not in self._states[e]["effect_list"] for e in entities)):
            raise AdapterError("bad-request")
        for key, length, maximum in (("hs_color", 2, (360, 100)), ("rgb_color", 3, (255, 255, 255))):
            if key in data and (not isinstance(data[key], list) or len(data[key]) != length
                                or any(not _number(v, 0, m) for v, m in zip(data[key], maximum))):
                raise AdapterError("bad-request")
        if "color_temp_kelvin" in data and not _integer(data["color_temp_kelvin"], 2000, 6536):
            raise AdapterError("bad-request")
        fields = {key: deepcopy(value) for key, value in data.items() if key != "entity_id"}
        self.calls.append(HACall(service, tuple(f"entity:{self._entities.index(e)}" for e in entities), fields))
        return []  # HA-shaped accepted response; no physical/state confirmation

    def websocket(self, message, callback):
        if not isinstance(message, dict) or message.get("type") != "subscribe_entities":
            raise AdapterError("unsupported")
        if message.keys() != {"id", "type", "entity_ids"} or not _integer(message["id"], 1, 9007199254740991):
            raise AdapterError("bad-request")
        entities = message["entity_ids"]
        allowed = {*self._entities, self._guard} - {None}
        if (not isinstance(entities, list) or not entities
                or any(not isinstance(entity, str) or entity not in allowed for entity in entities)
                or len(set(entities)) != len(entities)):
            raise AdapterError("bad-request")
        self._ws_requests.append(deepcopy(message))
        callback(dict(id=message["id"], type="result", success=self.subscription_authorized, result=None))
        if not self.subscription_authorized:
            return lambda: None
        selected = frozenset(entities) - self.denied_entities
        callback(dict(id=message["id"], type="event", event={"a": {
            entity: self._compressed(self._states[entity]) for entity in selected if entity in self._states}}))
        subscription = (selected, callback, message["id"])
        self._subscriptions.append(subscription)
        return lambda: self._subscriptions.remove(subscription) if subscription in self._subscriptions else None

    def subscribe(self, entities, callback):
        if not isinstance(entities, list) or not entities or any(not isinstance(entity, str) for entity in entities):
            raise AdapterError("bad-request")
        self._subscription_sequence += 1
        subscription = HAEntitySubscription(entities, callback, self._subscription_sequence)
        subscription.unsubscribe = self.websocket(dict(id=self._subscription_sequence,
            type="subscribe_entities", entity_ids=entities), subscription.receive)
        return subscription

    def disconnect(self):
        subscriptions, self._subscriptions = self._subscriptions, []
        for _, callback, _ in subscriptions:
            callback({"type": "disconnected"})

    @staticmethod
    def _compressed(state):
        return dict(s=state["state"], a={key: deepcopy(value) for key, value in state.items() if key != "state"})

    def emit(self, entity, state):
        if entity not in {*self._entities, self._guard} - {None}:
            return
        old = self._states.get(entity)
        if state is None:
            self._states.pop(entity, None)
            event = {"r": [entity]}
        elif old is None:
            self._states[entity] = deepcopy(state)
            event = {"a": {entity: self._compressed(state)}}
        else:
            self._states[entity] = deepcopy(state)
            before, after = self._compressed(old), self._compressed(state)
            plus = {"a": {key: value for key, value in after["a"].items() if before["a"].get(key) != value}}
            if before["s"] != after["s"]:
                plus["s"] = after["s"]
            event = {"c": {entity: {"+": plus, "-": {"a": list(before["a"].keys() - after["a"].keys())}}}}
        for selected, callback, identity in tuple(self._subscriptions):
            if entity in selected:
                callback(dict(id=identity, type="event", event=deepcopy(event)))

    def effects(self):
        states = [self._states.get(entity, {}) for entity in self._entities]
        if any("effect_list" not in state for state in states):
            return None, None  # unsupported differs from an empty supported list
        selectors = set(states[0]["effect_list"])
        for state in states[1:]:
            selectors.intersection_update(state["effect_list"])
        currents = [state.get("effect", "__unknown__") for state in states]
        known = all(current == currents[0] for current in currents) and currents[0] != "__unknown__"
        return sorted(selectors), (known, currents[0] if known else None)


@dataclass
class _PairingJob:
    deadline: float


class MemoryPairing:
    """Share one instance across areas with the same credential owner."""

    def __init__(self, clock, store: CredentialStore | None = None):
        self.clock, self.store = clock, store
        self._jobs: dict[str, _PairingJob] = {}
        self._validated: set[str] = set()

    def start(self, owner) -> PairingReply:
        if owner in self._validated:
            return PairingReply(200, True)
        job = self._jobs.get(owner)
        if job is not None and self.clock().mono >= job.deadline:
            self._jobs.pop(owner)
            job = None
        if job is None:
            self._jobs[owner] = _PairingJob(self.clock().mono + PAIRING_SECONDS)
        return PairingReply(202, False)

    def complete(self, owner) -> bool:
        job = self._jobs.get(owner)
        if job is None:
            return False
        current = lambda: self._jobs.get(owner) is job and self.clock().mono < job.deadline
        if not current():
            self._jobs.pop(owner, None)
            return False
        saved = False
        if self.store:
            try:
                # Synthetic material only. Real adapters must never expose theirs.
                saved = self.store(owner, b"synthetic-reference-only", deadline=job.deadline, is_current=current)
            except Exception:
                saved = False  # never render raw storage/transport exceptions
        accepted = saved is True and current()
        if accepted:
            self._validated.add(owner)
        self._jobs.pop(owner, None)
        return accepted

    def validated(self, owner) -> bool:
        job = self._jobs.get(owner)
        if job and self.clock().mono >= job.deadline:
            self._jobs.pop(owner)
        return owner in self._validated

    def revoke(self, owner):
        self._validated.discard(owner)
        self._jobs.pop(owner, None)


def _number(value, low, high):
    return type(value) in (float, int) and math.isfinite(value) and low <= value <= high


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def _colour(colour):
    if not isinstance(colour, dict):
        return False
    return (colour.keys() == {"ct"} and _integer(colour["ct"], 153, 500)
            or colour.keys() == {"hue", "sat"} and _number(colour["hue"], 0, 359.999999)
            and _number(colour["sat"], 0, 100) and round(colour["hue"], 1) == colour["hue"]
            and round(colour["sat"], 4) == colour["sat"])


def _settings(settings):
    if (not isinstance(settings, PlaySettings) or not isinstance(settings.program, str)
            or not re.fullmatch(r"[a-z0-9-]{1,24}", settings.program)
            or not _integer(settings.brightness, 1, 100) or not _integer(settings.round, 2, 3600)
            or not _integer(settings.offset, 0, 359) or not _integer(settings.transition, 0, 100)
            or settings.plays not in ("loop", "pingpong") or settings.direction not in ("forward", "reverse")):
        raise AdapterError("bad-request")


def _reference_layout(adapter):
    def point(pid, x, y, position):
        return dict(id=pid, x=x, y=y, position=position, placed="device")
    path = dict(rule="clockwise-v1", coordinate_space="normalized-device", aspect=1, points=[])
    if adapter == "pendant":
        path.update(rule="pendant-v2", points=[point("up", .5, 0, 0), point("down", .5, 1, 0)])
        return dict(type="pendant", points=["up", "down"]), path
    if adapter == "hue":
        positions = [(0, 1), (0, 0), (1, 0), (1, 1)]
        path.update(rule="tv-strip-v1", points=[point(f"channel:{i}", x, y, i / 4)
                                                   for i, (x, y) in enumerate(positions)])
        geometry = dict(type="hue-area", elements=[dict(id=0, kind="strip-segment", name="Strip",
                        path_role="strip", points=[p["id"] for p in path["points"]])],
                        channels=[dict(id=i, element=0, x=x, y=0, z=-y,
                                       members=[dict(service=0, index=i, light=0)])
                                  for i, (x, y) in enumerate(positions)],
                        segments=[dict(service=0, index=0, start=0, length=4)],
                        strip_order=[p["id"] for p in path["points"]])
    elif adapter == "nanoleaf":
        # Two 100-unit emitting Canvas squares and a classified non-emitting
        # accessory with no nominal size (one-unit placeholder).
        # Bounds include corners, rather than only the point-center box.
        path.update(aspect=.5, points=[point("panel:11", .5, .25, 0), point("panel:12", .5, .75, .5)])
        raw_panels = ((11, 0, 2, 100, True), (12, 100, 2, 0, True), (13, 50, 65535, 0, False))
        geometry = dict(type="nanoleaf", global_orientation=0, panels=[
            dict(id=i, x=0, y=y, orientation=0, **panel_side_length(reported, shape_type),
                 shape="square" if shape_type == 2 else "accessory", renderable=emitting)
            for i, y, shape_type, reported, emitting in raw_panels])
    elif adapter == "lametric-sky":
        path.update(coordinate_space="sky-pixel-canvas", points=[
            point("pixel:0:0", .25, .25, .875), point("pixel:1:0", .75, .25, .125),
            point("pixel:0:1", .25, .75, .625), point("pixel:1:1", .75, .75, .375)])
        geometry = dict(type="lametric-sky", pixel=dict(width=2, height=2), triangle=None,
                        tiles=None, fidelity="canvas")
    else:
        path.update(rule="strip-v1", points=[point("seg:0:0", 0, .5, 0), point("seg:0:1", 1, .5, .5)])
        geometry = dict(type="wled", led_count=2, matrix=None, segments=[dict(
            id=0, start=0, stop=2, start_y=0, stop_y=1, grouping=1, spacing=0, offset=0,
            reverse=False, mirror=False, reverse_y=False, mirror_y=False, transpose=False)])
    path["points"].sort(key=lambda p: p["position"])
    return geometry, path


# Producer nominal table, in vendor layout units. Canvas shapeType 2: 100.
# Source: Nanoleaf OpenAPI, §3.3 Layout Data, Shape Types and Side Lengths:
# https://nanoleaf.atlassian.net/wiki/spaces/nlapid/pages/2789310530
# The fixture's raw sizes are (11, type2, 100), (12, type2, 0),
# (13, unclassified non-emitting fixture accessory type65535, 0).
NOMINAL_PANEL_SIDES = {2: 100}


def panel_side_length(reported, shape_type):
    if not _number(reported, 0, 65535):
        raise AdapterError("bad-request")
    if reported > 0:
        return dict(side_length=reported, side_source="device")
    nominal = NOMINAL_PANEL_SIDES.get(shape_type)
    return dict(side_length=nominal if nominal is not None else 1,
                side_source="nominal" if nominal is not None else "placeholder")


class MemoryAdapter:
    """One instance per logical light. Mutable test controls are not HTTP routes."""

    def __init__(self, config: AdapterConfig, *, clock=None, pairing=None,
                 authorized=True, direct_authorized=None, ha_bound=True, verified_direct=False, ha=None,
                 ordered_recovery=False, temporary_display_verified=True, orientation_confirmed=False):
        self._lock = RLock()
        self._admission = Condition()
        self._transport_busy, self._look_waiters = False, 0
        self._waiter_sequence = self._latest_output = self._latest_look = 0
        self._draining = False
        self._dispatch_records = []
        self.config, self.clock = config, clock or ManualClock()
        self.pairing = pairing or MemoryPairing(self.clock)
        self.ha = ha or FakeHACore(("light.reference_up", "light.reference_down")
                                 if config.adapter == "pendant" else ("light.reference_0",))
        self._obs = RouteObservation(selected=config.mode, direct_paired=authorized if direct_authorized is None else direct_authorized,
                                     ha_authorized=authorized, ha_bound=ha_bound, ha_usable=True)
        optional_unverified = config.adapter == "lametric-sky" and config.mode == "direct" and not verified_direct
        self._obs = replace(self._obs, supported=not optional_unverified)
        self._support = Support(not optional_unverified, not optional_unverified,
                                config.mode == "home-assistant" or config.adapter not in ("hue", "pendant", "lametric-sky"),
                                not optional_unverified and config.adapter != "pendant")
        self._layout = self._effects = self._frame = None
        self._effects_invalid = False
        self._selectors = {}
        self._offline = False
        self._native_current = None
        self._verified_direct = verified_direct
        self.temporary_display_verified = temporary_display_verified
        # Synthetic validated display read; never a physical power-off claim.
        self.sky_display_verified = True
        self._sky_display = dict(brightness=80, brightness_mode="auto",
                                brightness_range=dict(min=1, max=100),
                                brightness_limit=dict(min=2, max=100))
        self._sky_restore = None
        self.orientation_confirmed = orientation_confirmed
        self._ordered_recovery = ordered_recovery  # synthetic synchronous barrier only
        self._generation = self._epoch = self._dispatch_sequence = 0
        self._quarantine = self._reconciliation = None
        self._next_dispatch = None
        self._reconciliation_flags = dict(ordered=True, control_complete=True,
                                          ownership_complete=True, device_derived=True)
        self._actual_state = dict(on=None, colour=None, effect=None, owner="none")
        self._physical_outputs = tuple(f"output:{i}" for i, _ in enumerate(
            _reference_layout(config.adapter)[1]["points"]))
        self.events: list[Capture] = []
        self._route_caches = {}

    @property
    def route(self):
        return self._obs.selected or self.config.mode

    @property
    def verified_direct(self):
        return self._verified_direct

    @_snapshot
    def _result(self, outcome, **kwargs):
        return DispatchResult(outcome, quarantine_epoch=self._quarantine.epoch if self._quarantine else None,
                              **kwargs)

    def _check(self, context, generation=None, route=None):
        if (not isinstance(context, DispatchContext) or not callable(context.is_current)
                or not _number(context.deadline, 0, float("1e100"))):
            raise AdapterError("deadline-exceeded")
        current = context.is_current()
        if current is not True:
            raise AdapterError("deadline-exceeded")
        self._check_fence(context, generation, route)

    @_snapshot
    def _check_fence(self, context, generation=None, route=None):
        if (self.clock().mono >= context.deadline
                or generation is not None and generation != self._generation
                or route is not None and route != self.route):
            raise AdapterError("deadline-exceeded")

    @_snapshot
    def _cancel_local(self):
        self._generation += 1
        self._frame = None

    @_snapshot
    def cancel(self):
        if self.config.listed_only:
            return self._result("not-sent", error="listed-only")
        self._cancel_local()
        return self._result("accepted", cancelled=True)

    @_snapshot
    def clear_frame(self):
        if self.config.listed_only:
            return self._result("not-sent", error="listed-only")
        self._frame = None
        return self._result("accepted")

    def publish_frame(self, frame, *, context=None):
        if self.config.listed_only:
            return self._result("not-sent", error="listed-only")
        try:
            with self._lock:
                generation, route, previous = self._generation, self.route, deepcopy(self._frame)
            self._check(context, generation, route)
            candidate = deepcopy(frame)
            if not previous or not isinstance(candidate, dict) or candidate.keys() != {"sent", "samples"}:
                raise AdapterError("bad-request")
            expected = deepcopy(previous)
            if not isinstance(candidate.get("sent"), dict):
                raise AdapterError("bad-request")
            program = candidate["sent"].get("program")
            if not isinstance(program, str) or not re.fullmatch(r"[a-z0-9-]{1,24}", program):
                raise AdapterError("bad-request")
            expected["sent"]["program"] = program
            sent = {k: v for k, v in expected["sent"].items() if k != "frame"}
            expected["sent"]["frame"] = revision(dict(sent=sent, samples=expected["samples"]))
            if candidate != expected:
                raise AdapterError("bad-request")
            require_fits(dict(contract_version=3, light=self.config.light, frame=candidate))
            self._check(context, generation, route)
            with self._lock:
                self._check_fence(context, generation, route)
                if self._frame != previous:
                    raise AdapterError("deadline-exceeded")
                self._frame = candidate
                return self._result("accepted", frame=deepcopy(candidate))
        except AdapterError as error:
            return self._result("not-sent", error=error.word)

    @_snapshot
    def connection_refusal(self, *, mode, fallback):
        if self.config.listed_only:
            return "listed-only"
        if mode not in ("direct", "home-assistant") or type(fallback) is not bool:
            return "bad-request"
        if (mode == "home-assistant" or fallback) and not self.observe().ha_bound:
            return "ha-unbound"
        if mode == "direct" and self.config.adapter == "lametric-sky" and not self._verified_direct:
            return "unsupported"
        return None

    @_snapshot
    def configure_connection(self, *, mode, fallback):
        refusal = self.connection_refusal(mode=mode, fallback=fallback)
        if refusal:
            return self._result("not-sent", error=refusal)
        previous = self.route
        selected = mode if mode != self.config.mode else previous
        self.config = replace(self.config, mode=mode, fallback=fallback)
        changed = selected != previous
        if changed:
            self._cancel_local()
            self._route_caches[previous] = (self._layout, self._effects, self._effects_invalid, self._selectors)
            self._layout, self._effects, self._effects_invalid, self._selectors = self._route_caches.get(
                selected, (None, None, False, {}))
            self._obs = replace(self._obs, selected=selected)
            supported = not (selected == "direct" and self.config.adapter == "lametric-sky"
                             and not self._verified_direct)
            self._obs = replace(self._obs, supported=supported)
            self._support = Support(supported, supported,
                                    selected == "home-assistant" or self.config.adapter not in ("hue", "pendant"),
                                    supported and self.config.adapter != "pendant")
            if selected == "direct" and self.config.adapter == "lametric-sky":
                self._support = replace(self._support, effects=False)
        return self._result("accepted", cancelled=changed)

    @_snapshot
    def effect_list_valid(self, *, at):
        return bool(self._effects and not self._effects_invalid and self._effects.list_valid(at))

    @_snapshot
    def snapshot(self):
        return deepcopy(AdapterSnapshot(self.observe(), self._generation, self._quarantine,
                                        self._reconciliation, tuple(self._dispatch_records)))

    @_snapshot
    def _enter_quarantine(self, components, *, route=None):
        previous = self._quarantine.dispatches if self._quarantine else ()
        route = route or self.route
        self._epoch += 1
        self._cancel_local()
        self._quarantine = QuarantineState(self._epoch, route, self._physical_outputs,
                                          previous + (self._dispatch_sequence,), (self.config.light, route))
        self._dispatch_records = (self._dispatch_records + [DispatchRecord(
            self._dispatch_sequence, self._epoch, "uncertain", self._draining)])[-32:]
        return self._result("uncertain", error="ambiguous-command", cancelled=True, components=components)

    def late_reply(self, *, epoch, ordinal, outcome):
        """Synthetic validated late reply; no physical evidence or epoch clearance.

        Production transports drain for D, retain their permit, and feed the
        same accounting channel after endpoint-specific validation. A memory
        fixture has no outstanding connection unless draining=True was queued.
        """
        if outcome not in ("accepted", "definitely-rejected", "known-partial"):
            raise AdapterError("bad-request")
        with self._admission, self._lock:
            for i, record in enumerate(self._dispatch_records):
                if (record.epoch, record.ordinal) == (epoch, ordinal) and record.outcome == "uncertain":
                    self._dispatch_records[i] = replace(record, outcome=outcome, draining=False, late_reply=True)
                    self._draining = False
                    self._transport_busy = False
                    self._admission.notify_all()
                    return self._result("accepted")
        return self._result("not-sent", error="ambiguous-command")

    def queue_dispatch(self, outcome, *, error=None, components=(), draining=False):
        """Test-only endpoint outcome, injected after complete input validation."""
        defaults = {"not-sent": "device-unreachable", "definitely-rejected": "device-unreachable",
                    "known-partial": "device-unreachable", "uncertain": "ambiguous-command"}
        # Validate using the shared type; never let a fixture create new words.
        components = tuple(components) or (() if outcome == "not-sent" else (outcome,))
        DispatchResult(outcome, outcome == "uncertain", 1 if outcome == "uncertain" else None,
                       error or defaults.get(outcome), components)
        self._next_dispatch = (outcome, error or defaults.get(outcome), components)
        self._next_draining = bool(draining)

    def _before_write(self, state, *, count=1):
        self._check(self._context, self._operation_generation, self._operation_route)
        outcome, error, components = self._next_dispatch or ("accepted", None, ())
        self._next_dispatch = None
        if outcome != "not-sent":
            self._dispatch_sequence += 1
        if outcome in ("accepted", "known-partial", "uncertain"):
            self._actual_state.update(deepcopy(state))  # synthetic device, never physical evidence
        if outcome == "uncertain":
            self._draining = getattr(self, "_next_draining", False)
            raise _Outcome(self._enter_quarantine(components or ("uncertain",), route=self._operation_route))
        if outcome != "accepted":
            cancelled = outcome == "known-partial"
            if cancelled:
                self._cancel_local()
            raise _Outcome(self._result(outcome, error=error, cancelled=cancelled,
                                        components=components or (() if outcome == "not-sent" else (outcome,))))
        self._expected_components = count
        self._components = [] if self.route == "home-assistant" else ["accepted"]

    def _ha_call(self, service, fields):
        self._check(self._context, self._operation_generation, self._operation_route)
        try:
            self.ha.call(service, fields)
        except AdapterError:
            raise  # FakeHACore proves its closed-table refusals happen pre-send
        except Exception:
            self._may_have_sent = True
            raise
        self._components.append("accepted")

    @_mutation(passive=True)
    def reconcile(self, *, epoch):
        if type(epoch) is not int or epoch < 1:
            raise AdapterError("bad-request")
        quarantine = self._quarantine
        if quarantine is None or epoch != quarantine.epoch:
            raise AdapterError("ambiguous-command")
        if self._offline:
            raise AdapterError("device-unreachable")
        observation = self.observe()
        if not observation.guard_known:
            raise AdapterError("sync-unknown")
        truth = connection_truth(self.config, replace(observation, ambiguous=False), self.clock())
        if not truth.paired:
            raise AdapterError("needs-secret" if self.route == "home-assistant"
                               or self.config.adapter == "lametric-sky" else "not-paired")
        evidence = ReconciliationSnapshot(epoch, self.clock(), self._dispatch_sequence,
                                          deepcopy(self._actual_state), **self._reconciliation_flags)
        self._check(self._context, self._operation_generation, self._operation_route)
        with self._lock:
            self._check_fence(self._context, self._operation_generation, self._operation_route)
            if self._quarantine == quarantine:
                self._reconciliation = evidence
                if evidence.qualifies(quarantine):
                    self._quarantine = None  # no receipt or playback restart

    @_snapshot
    def observe(self):
        # Completion is shared by credential owner and visible to every area's
        # status without a mutating pairing-status poll.
        return replace(self._obs, ambiguous=self._quarantine is not None,
                       direct_paired=self._obs.direct_paired
                       or self.pairing.validated(self.config.credential_owner))

    @_snapshot
    def truth(self, *, at=None):
        return connection_truth(self.config, self.observe(), at or self.clock())

    @_snapshot
    def capabilities(self, *, at=None) -> Capabilities:
        now = at or self.clock()
        layout = self.read_layout(at=now)
        classified = not (layout.geometry and layout.geometry.get("type") == "nanoleaf"
                          and any(p["shape"] == "unknown" for p in layout.geometry["panels"]))
        support = self._support
        if self.route == "home-assistant":
            support = replace(support, brightness=self.ha.brightness_supported)
        if self.config.adapter == "nanoleaf" and self.route == "direct" and not self.temporary_display_verified:
            support = replace(support, colour=False, spatial=False)
        if self.config.adapter == "lametric-sky" and self.route == "direct":
            support = replace(support, effects=False, on_off=support.on_off and self.sky_display_verified)
        return capabilities(self.config, self.truth(at=now), support,
                            layout.status == "ready" and classified,
                            self.effect_list_valid(at=now)
                            and self.read_effects(at=now).reason != "size-limit")

    @_snapshot
    def fault(self, *, offline=False, unauthorized=False, external_sync=False,
              guard_known=True, ambiguous=False):
        self._offline = offline
        self._actual_state["owner"] = "external" if external_sync else "none"
        if unauthorized:
            self.pairing.revoke(self.config.credential_owner)
        self._obs = replace(self._obs, direct_health=None if offline else self._obs.direct_health,
                            ha_health=None if offline else self._obs.ha_health,
                            direct_paired=self._obs.direct_paired and not unauthorized,
                            ha_authorized=self._obs.ha_authorized and not unauthorized,
                            external_sync=external_sync, guard_known=guard_known)
        if ambiguous:
            self._dispatch_sequence += 1
            self._enter_quarantine(("uncertain",))
        if offline or unauthorized or external_sync or not guard_known:
            self._cancel_local()

    @_mutation(passive=True)
    def refresh(self, surface):
        if surface not in ("health", "layout", "effect-list", "current"):
            raise AdapterError("bad-request")
        self.events.append(Capture(self.config.light, "read", self.clock().mono))
        if surface == "health":
            self._check(self._context, self._operation_generation, self._operation_route)
            self._obs = replace(self._obs, checked_at=self.clock().wall,
                                direct_health=None if self._offline else self.clock().mono,
                                ha_health=None if self._offline else self.clock().mono)
            return
        if self._offline:
            if self._layout:
                self._layout = replace(self._layout, failed=True)
            if self._effects:
                self._effects = replace(self._effects, failed=True)
            return
        if not self.truth().paired:
            return
        if surface == "layout" and self.route == "direct":
            geometry, path = _reference_layout(self.config.adapter)
            self._layout = LayoutCache(geometry, path, self.clock())
        elif surface == "effect-list" and self._support.effects:
            if self.route == "home-assistant":
                selectors, _ = self.ha.effects()
                self._check(self._context, self._operation_generation, self._operation_route)
                if selectors is None:
                    self._support = replace(self._support, effects=False)
                    self._effects = None
                    return
            else:
                selectors = ["Reference"]
            prefix = "ha" if self.route == "home-assistant" else {
                "nanoleaf": "nanoleaf", "lametric-sky": "sky", "wled": "wled"}[self.config.adapter]
            self._selectors = {(f"wled:{i}" if prefix == "wled" else f"{prefix}:" + revision([prefix, selector])): selector
                               for i, selector in enumerate(selectors)}
            try:
                items = tuple(EffectRef(key, self._selectors[key]) for key in sorted(self._selectors))
                if len(items) > 512:
                    raise AdapterError("size-limit")
                require_fits(Effects("ready", items).envelope(self.config.light))
            except AdapterError:
                self._effects_invalid, self._effects = True, None
                return
            self._effects_invalid = False
            # List reads do not fabricate/renew a current observation.
            observed = self._effects.observed if self._effects else Moment(0, -31)
            current = self._effects.current if self._effects else ()
            self._effects = EffectsCache(items, current, self.clock(), observed,
                                        unknown_current=not bool(current))
        elif surface == "current" and self._effects:
            known, selected = True, self._native_current
            if self.route == "home-assistant":
                _, current = self.ha.effects()
                self._check(self._context, self._operation_generation, self._operation_route)
                known, selected = current if current else (False, None)
            match = next((ref for ref in self._effects.items if self._selectors[ref.id] == selected), None)
            if known and selected is not None and match is None:
                # Observed-but-unlisted selectors stay visible, never selectable.
                prefix = "ha" if self.route == "home-assistant" else (
                    "sky" if self.config.adapter == "lametric-sky" else "nanoleaf")
                if self.config.adapter == "wled" and self.route == "direct":
                    known = False  # no validated numeric selector for this synthetic case
                else:
                    try:
                        match = EffectRef(prefix + ":" + revision([prefix, selected]), selected)
                    except AdapterError:
                        self._effects_invalid, self._effects = True, None
                        return
            scope = "segment:0" if self.config.adapter == "wled" and self.route == "direct" else "all"
            self._effects = replace(self._effects, current=(EffectCurrent(scope, match),) if known else (),
                                    observed=self.clock(), failed=False, unknown_current=not known)

    @_snapshot
    def read_layout(self, *, at=None) -> Layout:
        now = at or self.clock()
        if self.route == "home-assistant":
            result = Layout("unsupported", reason="home-assistant")
        elif not self.truth(at=now).paired:
            result = Layout("unavailable", reason="not-paired")
        elif self._layout:
            result = self._layout.read(now)
            if (self.config.adapter == "nanoleaf" and result.geometry
                    and result.geometry.get("global_orientation") != 0 and not self.orientation_confirmed):
                result = Layout("unavailable", reason="orientation-unconfirmed")
        else:
            result = Layout("unavailable", reason="device-unreachable")
        return deepcopy(result)

    @_snapshot
    def read_effects(self, *, at=None) -> Effects:
        now = at or self.clock()
        if self._effects_invalid:
            result = Effects("unavailable", reason="size-limit")
        elif not self._support.effects:
            result = Effects("unsupported", reason="not-supported")
        elif not self.truth(at=now).paired:
            result = Effects("unavailable", reason="not-paired")
        elif self._effects:
            result = self._effects.read(now)
        else:
            result = Effects("unavailable", reason="device-unreachable")
        try:
            require_fits(result.envelope(self.config.light))
        except AdapterError:
            result = Effects("unavailable", reason="size-limit")
        return deepcopy(result)

    def _allow(self, *, recovery=False):
        truth = self.truth()
        if recovery and truth.connection["blocked"] == "ambiguous-command":
            # Only the opted-in, synchronous fake off barrier. Other safety
            # rows still win, and response acceptance leaves the epoch intact.
            truth = connection_truth(self.config, replace(self.observe(), ambiguous=False), self.clock())
        if truth.state != "ready":
            raise AdapterError(truth.connection["blocked"] or "device-unreachable")

    def _publish(self, samples, settings, effect=None):
        sent = dict(at=self.clock().wall, route=self.route,
                    **asdict(settings), effect=asdict(effect) if effect else None,
                    confirmation="response")
        if effect:
            sent["program"] = None  # independent effect press; mapped effects belong to controller
        public = [asdict(sample) for sample in samples]
        digest = revision(dict(sent=sent, samples=public))
        result = dict(sent=dict(sent, frame=digest), samples=public)
        require_fits(dict(contract_version=3, light=self.config.light, frame=result))
        return result

    @_mutation()
    def apply_colours(self, frame: ColourFrame):
        self._allow()  # listed-only/sync checks precede any mutation
        if self.route == "direct" and self._sky_restore is not None and not self.sky_display_verified:
            raise AdapterError("unsupported")
        if not isinstance(frame, ColourFrame):
            raise AdapterError("bad-request")
        if not self.capabilities().colour:
            raise AdapterError("unsupported")
        _settings(frame.settings)
        if (not _number(frame.phase, 0, 1) or frame.phase == 1
                or not isinstance(frame.samples, (tuple, list)) or not frame.samples
                or len(frame.samples) > MAX_FRAME_SAMPLES
                or any(not isinstance(s, Sample) or not _colour(s.colour) for s in frame.samples)):
            raise AdapterError("bad-request")
        if self.route == "direct" and self.config.adapter == "pendant":
            expected = ["up", "down"]
        elif self.route == "direct":
            layout = self.read_layout()
            if layout.reason == "size-limit":
                raise AdapterError("layout-size-limit")
            if layout.reason in ("invalid-layout", "orientation-unconfirmed"):
                raise AdapterError("unsupported")
            if layout.status != "ready":
                raise AdapterError("cache-stale")
            if not self.capabilities().spatial:
                raise AdapterError("unsupported")
            expected = [p["id"] for p in layout.path["points"]]
            if self.config.adapter != "pendant" and frame.layout_revision != layout.revision:
                raise AdapterError("cache-stale")
        else:
            expected = [f"entity:{i}" for i in range(len(self.ha._entities))]
        if [sample.point for sample in frame.samples] != expected:
            raise AdapterError("bad-request")
        if (self.route == "home-assistant" and self.config.adapter != "pendant"
                and any(s.colour != frame.samples[0].colour for s in frame.samples)):
            raise AdapterError("bad-request")
        result = self._publish(frame.samples, frame.settings)
        state = dict(on=True, colour=[asdict(s) for s in frame.samples], effect=None)
        if self.config.adapter == "lametric-sky" and self.route == "direct":
            state["pixel_brightness"] = frame.settings.brightness
        self._before_write(state,
                           count=len(frame.samples) if self.route == "home-assistant" else 1)
        self._sky_start()
        if self.route == "home-assistant":
            for entity, sample in zip(self.ha._entities, frame.samples):
                colour = sample.colour
                fields = (dict(hs_color=[colour["hue"], colour["sat"]]) if "hue" in colour
                          else dict(color_temp_kelvin=round(1000000 / colour["ct"])))
                if self.capabilities().brightness:
                    fields["brightness_pct"] = frame.settings.brightness
                self._ha_call("turn_on", dict(entity_id=[entity], **fields))
        self.events.append(Capture(self.config.light, "colour", self.clock().mono, tuple(expected)))
        self._native_current = None
        return deepcopy(result)

    @_mutation()
    def play_effect(self, effect: str, settings: PlaySettings):
        self._allow()
        _settings(settings)
        if not self._support.effects:
            raise AdapterError("unsupported")
        if self.read_effects().reason == "size-limit":
            raise AdapterError("unsupported")
        if not self._effects or not self._effects.list_valid(self.clock()):
            raise AdapterError("cache-stale")
        ref = next((ref for ref in self._effects.items if ref.id == effect), None)
        if ref is None:
            raise AdapterError("bad-request")
        result = self._publish((), settings, ref)
        self._before_write(dict(on=True, effect=asdict(ref), colour=None))
        if self.route == "home-assistant":
            self._ha_call("turn_on", dict(entity_id=list(self.ha._entities), effect=self._selectors[effect],
                **(dict(brightness_pct=settings.brightness) if self.capabilities().brightness else {})))
        self.events.append(Capture(self.config.light, "effect", self.clock().mono))
        self._native_current = self._selectors[effect]
        return deepcopy(result)

    @_mutation()
    def update_brightness(self, settings: PlaySettings):
        self._allow()
        _settings(settings)
        if not self.capabilities().brightness or not self._frame or not self._frame["sent"]["effect"]:
            raise AdapterError("unsupported")
        result = self._publish((), settings, EffectRef(**self._frame["sent"]["effect"]))
        self._before_write(dict(brightness=settings.brightness))
        if self.route == "home-assistant":
            self._ha_call("turn_on", dict(entity_id=list(self.ha._entities), brightness_pct=settings.brightness))
        self.events.append(Capture(self.config.light, "colour", self.clock().mono))
        return deepcopy(result)

    @_mutation()
    def set_power(self, on, *, colour=None, brightness=200, transition=2, stop=False, brightness_percent=None):
        self._allow(recovery=self._ordered_recovery and stop is True and on is False)
        if on and self.config.adapter == "nanoleaf" and self.route == "direct" and not self.temporary_display_verified:
            raise AdapterError("unsupported")  # temporary-display path unverified
        if not self.capabilities().on_off:
            raise AdapterError("unsupported")
        if (type(on) is not bool or type(stop) is not bool or not _integer(brightness, 1, 254)
                or not _number(transition, 0, 3600)
                or colour is not None and (not isinstance(colour, Mapping) or not _colour(dict(colour)))):
            raise AdapterError("bad-request")
        if brightness_percent is not None and not _integer(brightness_percent, 1, 100):
            raise AdapterError("bad-request")
        state = dict(on=on, colour=dict(colour) if colour else None, effect=None, brightness=brightness)
        if self.config.adapter == "lametric-sky" and self.route == "direct":
            state.pop("brightness")  # A12 gain belongs to pixels, never the display.
            if on:
                state["pixel_brightness"] = brightness / 254 * 100 if brightness_percent is None else brightness_percent
        self._before_write(state)
        if self.config.adapter == "lametric-sky" and self.route == "direct":
            if on:
                self._sky_start()
            else:
                if self._sky_restore is None:
                    self._sky_restore = deepcopy(self._sky_display)
                minimum = self._sky_display.get("brightness_limit", self._sky_display["brightness_range"])["min"]
                self._actual_state["stream"] = "stopped"
                self.events.append(Capture(self.config.light, "release", self.clock().mono))
                self._sky_display.update(brightness=minimum, brightness_mode="manual")
                self._actual_state.update(brightness=minimum, brightness_mode="manual")
                # This in-memory readback is the fixture's display proof.
                self.events.append(Capture(self.config.light, "read", self.clock().mono))
                if self._sky_display["brightness"] != minimum or self._sky_display["brightness_mode"] != "manual":
                    raise AdapterError("device-unreachable")
        if self.route == "home-assistant":
            fields = dict(entity_id=list(self.ha._entities), transition=transition)
            if on:
                if self.capabilities().brightness:
                    fields["brightness_pct"] = brightness / 254 * 100 if brightness_percent is None else brightness_percent
                if colour:
                    if "hue" in colour:
                        fields["hs_color"] = [colour["hue"], colour["sat"]]
                    else:
                        fields["color_temp_kelvin"] = round(1000000 / colour["ct"])
            self._ha_call("turn_on" if on else "turn_off", fields)
        self.events.append(Capture(self.config.light, "colour" if on else "off", self.clock().mono))
        self._frame = None

    def _sky_start(self):
        if self.config.adapter == "lametric-sky" and self.route == "direct":
            if self._sky_restore is not None:
                if not self.sky_display_verified:
                    raise AdapterError("unsupported")
                self._sky_display = self._sky_restore
                self._sky_restore = None
                self._actual_state.update(brightness=self._sky_display["brightness"],
                                          brightness_mode=self._sky_display["brightness_mode"])
            self._actual_state["stream"] = "receiving"

    @_mutation()
    def resume_display(self):
        """QA engine's synthetic Sky Start action; no new application route."""
        self._allow()
        if not self.capabilities().on_off:
            raise AdapterError("unsupported")
        self._before_write(dict(on=True))
        self._sky_start()
        self.events.append(Capture(self.config.light, "colour", self.clock().mono))

    @_snapshot
    def read_frame(self):
        if self.config.adapter == "pendant":
            raise AdapterError("unsupported")
        return dict(contract_version=3, light=self.config.light, frame=deepcopy(self._frame))

    @_mutation()
    def pairing_start(self):
        if self.config.listed_only:
            raise AdapterError("listed-only")
        if self.route == "home-assistant":
            if not self._obs.ha_bound:
                raise AdapterError("ha-unbound")
            if not self._obs.ha_authorized:
                raise AdapterError("needs-secret")
            if not self.truth().reachable:
                raise AdapterError("device-unreachable")
            return PairingReply(200, True)
        if self.pairing_status():
            return PairingReply(200, True)
        if self.config.adapter in ("hue", "nanoleaf"):
            if not self.truth().reachable:
                raise AdapterError("device-unreachable")
            return self.pairing.start(self.config.credential_owner)
        raise AdapterError("needs-secret" if self.config.adapter == "lametric-sky" else "not-paired")

    def pairing_status(self):
        obs = self.observe()
        if self.route == "home-assistant":
            return bool(obs.ha_bound and obs.ha_authorized)
        return bool(self.config.adapter == "wled" or obs.direct_paired)


def make_memory_adapter(adapter, *, light=None, mode=None, clock=None, listed_only=False, **kwargs):
    """Direct-first fixtures; Sky needs explicitly provisioned owner authority."""
    if adapter == "lametric-sky":
        kwargs.setdefault("verified_direct", True)
        kwargs.setdefault("direct_authorized", False)
        kwargs.setdefault("ha_bound", False)
    config = AdapterConfig(light or ("pendant" if adapter == "pendant" else "reference-" + adapter), adapter,
                           mode or "direct", listed_only)
    return MemoryAdapter(config, clock=clock, **kwargs)
