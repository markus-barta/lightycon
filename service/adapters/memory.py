"""Deterministic reference adapters, with no sockets, files, sleeps or real keys.

These are conformance/fake building blocks, not production transports or a v3
HTTP fake. Explicit refresh/button/fault calls stand in for background work.
"""

from copy import deepcopy
from dataclasses import asdict, dataclass, replace
import math
import re

from .base import (
    AdapterConfig, AdapterError, Capabilities, ColourFrame, CredentialStore,
    EffectCurrent, EffectRef, Effects, EffectsCache, Layout, LayoutCache, Moment,
    PairingReply, PlaySettings, RouteObservation, Sample, Support,
    MAX_FRAME_SAMPLES, PAIRING_SECONDS, capabilities, connection_truth,
    require_fits, revision,
)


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
        self._subscriptions = []
        self.calls: list[HACall] = []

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

    def subscribe(self, entities, callback):
        allowed = {*self._entities, self._guard} - {None}
        if (not isinstance(entities, (list, tuple)) or not entities
                or any(entity not in allowed for entity in entities) or len(set(entities)) != len(entities)):
            raise AdapterError("bad-request")
        subscription = (frozenset(entities), callback)
        self._subscriptions.append(subscription)
        return lambda: self._subscriptions.remove(subscription)

    def emit(self, entity, state):
        if entity not in {*self._entities, self._guard} - {None}:
            return
        self._states[entity] = deepcopy(state)
        for selected, callback in tuple(self._subscriptions):
            if entity in selected:
                callback(entity, deepcopy(state))

    def effects(self):
        states = [self._states[entity] for entity in self._entities]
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
    if (not re.fullmatch(r"[a-z0-9-]{1,24}", settings.program)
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
        # Two 100-unit emitting Canvas squares; the third square demonstrates
        # an unknown vendor shape with a zero size (one-unit placeholder).
        # Bounds include corners, rather than only the point-center box.
        path.update(aspect=.5, points=[point("panel:11", .5, .25, 0), point("panel:12", .5, .75, .5)])
        raw_panels = ((11, 0, 2, 100, True), (12, 100, 2, 0, True), (13, 50, 65535, 0, False))
        geometry = dict(type="nanoleaf", global_orientation=0, panels=[
            dict(id=i, x=0, y=y, orientation=0, **panel_side_length(reported, shape_type),
                 shape="square" if shape_type == 2 else "unknown", renderable=emitting)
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
                 authorized=True, direct_authorized=None, ha_bound=True, verified_direct=False, ha=None):
        self.config, self.clock = config, clock or ManualClock()
        self.pairing = pairing or MemoryPairing(self.clock)
        self.ha = ha or FakeHACore(("light.reference_up", "light.reference_down")
                                 if config.adapter == "pendant" else ("light.reference_0",))
        self._obs = RouteObservation(selected=config.mode, direct_paired=authorized if direct_authorized is None else direct_authorized,
                                     ha_authorized=authorized, ha_bound=ha_bound, ha_usable=True)
        optional_unverified = config.adapter == "lametric-sky" and config.mode == "direct" and not verified_direct
        self._obs = replace(self._obs, supported=not optional_unverified)
        self._support = Support(not optional_unverified, not optional_unverified,
                                config.adapter not in ("hue", "pendant") or config.mode == "home-assistant",
                                not optional_unverified and config.adapter != "pendant")
        self._layout = self._effects = self._frame = None
        self._effects_invalid = False
        self._selectors = {}
        self._offline = False
        self._native_current = None
        self.events: list[Capture] = []
        self._route_caches = {}

    @property
    def route(self):
        return self._obs.selected or self.config.mode

    def configure_connection(self, *, mode, fallback):
        previous = self.route
        # Saving fallback cannot change the route of an accepted run. Changing
        # the configured mode selects that mode; the controller drains first.
        selected = mode if mode != self.config.mode else previous
        self.config = replace(self.config, mode=mode, fallback=fallback)
        if selected != previous:
            self._route_caches[previous] = (self._layout, self._effects, self._effects_invalid, self._selectors)
            self._layout, self._effects, self._effects_invalid, self._selectors = self._route_caches.get(selected, (None, None, False, {}))
            self._obs = replace(self._obs, selected=selected)
            self._support = replace(self._support, effects=selected == "home-assistant" or self.config.adapter not in ("hue", "pendant"))

    def clear_frame(self):
        self._frame = None

    def publish_frame(self, frame):
        self._frame = deepcopy(frame)

    def effect_list_valid(self, *, at):
        return self._effects is not None and not self._effects_invalid and self._effects.list_valid(at)

    def observe(self):
        # Completion is shared by credential owner and visible to every area's
        # status without a mutating pairing-status poll.
        return replace(self._obs, direct_paired=self._obs.direct_paired
                       or self.pairing.validated(self.config.credential_owner))

    def truth(self, *, at=None):
        return connection_truth(self.config, self.observe(), at or self.clock())

    def capabilities(self, *, at=None) -> Capabilities:
        now = at or self.clock()
        return capabilities(self.config, self.truth(at=now), self._support,
                            self.read_layout(at=now).status == "ready",
                            self.effect_list_valid(at=now)
                            and self.read_effects(at=now).reason != "size-limit")

    def fault(self, *, offline=False, unauthorized=False, external_sync=False,
              guard_known=True, ambiguous=False):
        self._offline = offline
        if unauthorized:
            self.pairing.revoke(self.config.credential_owner)
        self._obs = replace(self._obs, direct_health=None if offline else self._obs.direct_health,
                            ha_health=None if offline else self._obs.ha_health,
                            direct_paired=self._obs.direct_paired and not unauthorized,
                            ha_authorized=self._obs.ha_authorized and not unauthorized,
                            external_sync=external_sync, guard_known=guard_known, ambiguous=ambiguous)
        if offline:
            self._frame = None

    def refresh(self, surface):
        if surface not in ("health", "layout", "effect-list", "current"):
            raise AdapterError("bad-request")
        self.events.append(Capture(self.config.light, "read", self.clock().mono))
        if surface == "health":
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
            if known:
                # Actual state, rather than a health ping, reconciles the one
                # light whose previous command was ambiguous.
                self._obs = replace(self._obs, ambiguous=False)

    def read_layout(self, *, at=None) -> Layout:
        now = at or self.clock()
        if self.route == "home-assistant":
            result = Layout("unsupported", reason="home-assistant")
        elif not self.truth(at=now).paired:
            result = Layout("unavailable", reason="not-paired")
        elif self._layout:
            result = self._layout.read(now)
        else:
            result = Layout("unavailable", reason="device-unreachable")
        return deepcopy(result)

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

    def _allow(self, *, safe=False):
        truth = self.truth()
        if safe and truth.connection["blocked"] == "ambiguous-command":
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

    def apply_colours(self, frame: ColourFrame):
        self._allow()  # listed-only/sync checks precede any mutation
        if not self.capabilities().colour:
            raise AdapterError("unsupported")
        _settings(frame.settings)
        if (not _number(frame.phase, 0, 1) or frame.phase == 1 or not frame.samples
                or len(frame.samples) > MAX_FRAME_SAMPLES or any(not _colour(s.colour) for s in frame.samples)):
            raise AdapterError("bad-request")
        if self.route == "direct" and self.config.adapter == "pendant":
            expected = ["up", "down"]
        elif self.route == "direct":
            layout = self.read_layout()
            if layout.reason == "size-limit":
                raise AdapterError("layout-size-limit")
            if layout.status != "ready":
                raise AdapterError("cache-stale")
            if not self._support.spatial:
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
        if self.route == "home-assistant":
            for entity, sample in zip(self.ha._entities, frame.samples):
                colour = sample.colour
                fields = (dict(hs_color=[colour["hue"], colour["sat"]]) if "hue" in colour
                          else dict(color_temp_kelvin=round(1000000 / colour["ct"])))
                self.ha.call("turn_on", dict(entity_id=[entity], brightness_pct=frame.settings.brightness, **fields))
        self.events.append(Capture(self.config.light, "colour", self.clock().mono, tuple(expected)))
        self._native_current = None
        self._frame = deepcopy(result)
        return deepcopy(result)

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
        if self.route == "home-assistant":
            self.ha.call("turn_on", dict(entity_id=list(self.ha._entities), effect=self._selectors[effect],
                                         brightness_pct=settings.brightness))
        self.events.append(Capture(self.config.light, "effect", self.clock().mono))
        self._native_current = self._selectors[effect]
        self._frame = deepcopy(result)
        return deepcopy(result)

    def set_power(self, on, *, colour=None, brightness=200, transition=2):
        self._allow(safe=True)
        if not self.capabilities().on_off:
            raise AdapterError("unsupported")
        if (type(on) is not bool or not _integer(brightness, 1, 254)
                or not _number(transition, 0, 3600) or colour is not None and not _colour(dict(colour))):
            raise AdapterError("bad-request")
        if self.route == "home-assistant":
            fields = dict(entity_id=list(self.ha._entities), transition=transition)
            if on:
                fields["brightness_pct"] = brightness / 254 * 100
                if colour:
                    if "hue" in colour:
                        fields["hs_color"] = [colour["hue"], colour["sat"]]
                    else:
                        fields["color_temp_kelvin"] = round(1000000 / colour["ct"])
            self.ha.call("turn_on" if on else "turn_off", fields)
        self.events.append(Capture(self.config.light, "colour" if on else "off", self.clock().mono))
        self._frame = None
        self._obs = replace(self._obs, ambiguous=False)

    def read_frame(self):
        if self.config.adapter == "pendant":
            raise AdapterError("unsupported")
        return dict(contract_version=3, light=self.config.light, frame=deepcopy(self._frame))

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
    """Sky defaults to HA, all others direct; no implicit network activation."""
    config = AdapterConfig(light or ("pendant" if adapter == "pendant" else "reference-" + adapter), adapter,
                           mode or ("home-assistant" if adapter == "lametric-sky" else "direct"), listed_only)
    return MemoryAdapter(config, clock=clock, **kwargs)
