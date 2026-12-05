"""LaMetric Sky's initial, whole-light Home Assistant route.

No direct key, discovery, network library, credential I/O or controller import.
Inject a privately provisioned HAClient, reviewed 1..4 light entities, validated
authority and a clock. Construction and projections do no I/O. Only explicit
scheduler refreshes and guarded commands call the client. The client/controller
must enforce shared HA/controller budgets, bounded I/O and generation leases.
Polling uses only individual states; no unfiltered event subscription is needed.

Native HA states use ``attributes``. FakeHACore's flat states and closed service
table require ``reference_profile=True`` for its HS/CT/brightness/transition test profile.
Missing native capability metadata never enables those optional fields.
"""

from colorsys import hsv_to_rgb, rgb_to_hsv
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
import math
import re
from threading import Lock
import time
from typing import Callable, Mapping

from .base import (
    AdapterConfig, AdapterError, Clock, ColourFrame, EffectCurrent, EffectRef,
    Effects, EffectsCache, HAClient, HEALTH_REFRESH_SECONDS, Layout, MAX_FRAME_SAMPLES, MAX_RAW_BYTES,
    Moment, PairingReply, PlaySettings, REQUEST_SECONDS, RouteObservation, Sample,
    Support, capabilities, canonical_bytes, connection_truth, require_fits, revision, valid_text,
)


def _clock():
    return Moment(time.time(), time.monotonic())


def _number(value, low, high):
    return type(value) in (float, int) and low <= value <= high and math.isfinite(value)


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def _settings(value):
    if (not isinstance(value, PlaySettings) or not isinstance(value.program, str)
            or not re.fullmatch(r"[a-z0-9-]{1,24}", value.program)
            or not _integer(value.brightness, 1, 100) or not _integer(value.round, 2, 3600)
            or not _integer(value.offset, 0, 359) or not _integer(value.transition, 0, 100)
            or value.plays not in ("loop", "pingpong")
            or value.direction not in ("forward", "reverse")):
        raise AdapterError("bad-request")


def _colour(value, *, sample=False):
    if not isinstance(value, Mapping):
        raise AdapterError("bad-request")
    if value.keys() == {"ct"} and _integer(value["ct"], 153, 500):
        return dict(value)
    if (value.keys() == {"hue", "sat"} and _number(value["hue"], 0, 720)
            and _number(value["sat"], 0, 100) and round(value["sat"], 4) == value["sat"]
            and round(value["hue"], 4) == value["hue"]
            and (not sample or value["hue"] < 360 and round(value["hue"], 1) == value["hue"])):
        return dict(hue=round(value["hue"], 1) % 360, sat=value["sat"])
    raise AdapterError("bad-request")


def _rgb_channels(colour):
    """Inherited xy-srgb-d65-v1 endpoint conversion, independent of brightness."""
    if "hue" in colour:
        return hsv_to_rgb(colour["hue"] / 360, colour["sat"] / 100, 1)
    kelvin = 1000000 / colour["ct"]
    if kelvin <= 4000:
        x = -.2661239e9 / kelvin**3 - .2343580e6 / kelvin**2 + .8776956e3 / kelvin + .179910
    else:
        x = -3.0258469e9 / kelvin**3 + 2.1070379e6 / kelvin**2 + .2226347e3 / kelvin + .240390
    if kelvin <= 2222:
        y = -1.1063814*x**3 - 1.34811020*x**2 + 2.18555832*x - .20219683
    elif kelvin <= 4000:
        y = -.9549476*x**3 - 1.37418593*x**2 + 2.09137015*x - .16748867
    else:
        y = 3.0817580*x**3 - 5.87338670*x**2 + 3.75112997*x - .37001483
    a, b, c = .4124564, .3575761, .1804375
    d, e, f = .2126729, .7151522, .0721750
    g, h, i = .0193339, .1191920, .9503041
    det = a*(e*i-f*h) - b*(d*i-f*g) + c*(d*h-e*g)
    inverse = ((e*i-f*h, c*h-b*i, b*f-c*e),
               (f*g-d*i, a*i-c*g, c*d-a*f),
               (d*h-e*g, b*g-a*h, a*e-b*d))
    xyz = (x / y, 1, (1-x-y) / y)
    linear = [max(0, sum(v*t for v, t in zip(row, xyz)) / det) for row in inverse]
    scale = max(1, *linear)
    channels = [v / scale for v in linear]
    return [12.92*v if v <= .0031308 else 1.055*v**(1/2.4)-.055 for v in channels]


@dataclass(frozen=True)
class _Capture:
    light: str
    operation: str
    at: float
    points: tuple[str, ...] = ()


class LaMetricSkyHAAdapter:
    """base.Adapter implementation; optional direct Sky always refuses control.

    ``authorized`` means already passively validated HA authority supplied by the
    credential-owning client. It cannot be established by a health response.
    ``is_current`` is the controller's route/generation/ownership fence. After
    cancellation create a fresh controller lease before accepting fresh intent.
    """

    def __init__(self, config: AdapterConfig, *, ha: HAClient, entities: tuple[str, ...],
                 clock: Clock = _clock, authorized: bool = False,
                 is_current: Callable[[], bool] = lambda: True, reference_profile: bool = False):
        if (config.adapter != "lametric-sky" or type(authorized) is not bool or type(reference_profile) is not bool
                or not isinstance(entities, tuple) or len(entities) > 4
                or any(not isinstance(entity, str) or not re.fullmatch(r"light\.[a-z0-9_]+", entity)
                       for entity in entities) or len(set(entities)) != len(entities)):
            raise AdapterError("bad-request")
        self.config, self.clock = config, clock
        self._ha, self._entities, self._is_current = ha, entities, is_current
        self._reference_profile = reference_profile
        self._obs = RouteObservation(selected=config.mode, ha_authorized=authorized,
                                     ha_bound=bool(entities), supported=config.mode == "home-assistant")
        self._support = Support(False, False, False, False)
        self._modes, self._brightness, self._transition = frozenset(), False, False
        self._kelvin = (2000, 6536)
        self._effects, self._frame = None, None
        self._list_failed = self._current_failed = False
        self._selectors = {}
        self._effects_invalid = False
        self._generation, self._inflight = 0, Lock()
        self.events = []  # public-safe fake capture, no entities/payloads/paths

    def observe(self):
        return self._obs

    def _record(self, operation, points=()):
        # Capture history belongs to explicit fake fixtures, never a long-lived
        # production adapter. Default construction retains only the last frame.
        if self._reference_profile:
            self.events.append(_Capture(self.config.light, operation, self.clock().mono, points))

    def truth(self, *, at=None):
        return connection_truth(self.config, self._obs, at or self.clock())

    def capabilities(self, *, at=None):
        now = at or self.clock()
        valid = self._effects is not None and not self._effects_invalid and self._effects.list_valid(now)
        return capabilities(self.config, self.truth(at=now), self._support, False, valid)

    def read_layout(self, *, at=None):
        return Layout("unsupported", reason="home-assistant" if self.config.mode == "home-assistant"
                      else "not-supported")

    def read_effects(self, *, at=None):
        now = at or self.clock()
        if self.config.mode == "direct" or not self._support.effects:
            result = Effects("unsupported", reason="not-supported")
        elif not self.truth(at=now).paired:
            result = Effects("unavailable", reason="not-paired")
        elif self._effects_invalid:
            result = Effects("unavailable", reason="size-limit")
        elif self._effects:
            result = self._effects.read(now)
        else:
            result = Effects("unavailable", reason="device-unreachable")
        try:
            require_fits(result.envelope(self.config.light))
        except AdapterError:
            result = Effects("unavailable", reason="size-limit")
        return deepcopy(result)

    def read_frame(self):
        return dict(contract_version=3, light=self.config.light, frame=deepcopy(self._frame))

    def invalidate(self):
        """Cancel queued/in-flight publication; never send a restoring command."""
        self._generation += 1
        self._frame = None

    def update_guard(self, *, external_sync: bool, known: bool = True):
        """Private verified owner signal; unknown/external ownership fails closed."""
        if type(external_sync) is not bool or type(known) is not bool:
            raise AdapterError("bad-request")
        if external_sync or not known:
            self.invalidate()
        self._obs = replace(self._obs, external_sync=external_sync, guard_known=known)

    def _allow(self):
        if self.config.listed_only:
            raise AdapterError("listed-only")
        if self.config.mode == "direct":
            raise AdapterError("unsupported")
        truth = self.truth()
        if truth.state != "ready":
            raise AdapterError(truth.connection["blocked"] or "device-unreachable")
        if not self._is_current():
            raise AdapterError("stale")

    @contextmanager
    def _operation(self, *, window=REQUEST_SECONDS):
        if not self._inflight.acquire(blocking=False):
            raise AdapterError("device-unreachable")
        try:
            yield self._generation, self.clock().mono + window
        finally:
            self._inflight.release()

    def _check(self, operation):
        generation, deadline = operation
        if generation != self._generation or not self._is_current():
            raise AdapterError("stale")
        if self.clock().mono >= deadline:
            raise AdapterError("deadline-exceeded")

    def _failed(self, word):
        self.invalidate()
        self._obs = replace(self._obs, ha_health=None, ha_usable=False,
                            ha_authorized=self._obs.ha_authorized and word != "needs-secret",
                            ambiguous=self._obs.ambiguous or word == "ambiguous-command")
        if self._effects:
            self._effects = replace(self._effects, failed=True)

    def _request(self, method, path, operation, body=None):
        self._check(operation)
        word = None
        try:
            response = self._ha.request(method, path, body)
        except AdapterError as exc:
            # A fixed transport refusal is definitive; an unknown write outcome
            # must be quarantined. Never retain/render the transport exception.
            word = exc.word if exc.word in ("needs-secret", "device-unreachable", "unsupported",
                                            "bad-request", "ambiguous-command") else (
                "ambiguous-command" if method == "POST" else "device-unreachable")
        except Exception:
            word = "ambiguous-command" if method == "POST" else "device-unreachable"
        if word:
            self._failed(word)
            raise AdapterError(word) from None
        if method == "POST" and self.clock().mono >= operation[1]:
            self._failed("ambiguous-command")
            raise AdapterError("ambiguous-command")
        self._check(operation)
        # Bound decoded responses as well as the transport's mandatory raw 1MiB
        # parser limit. Responses never enter captures or public frames.
        try:
            oversized = len(canonical_bytes(response)) > MAX_RAW_BYTES
        except (TypeError, ValueError, UnicodeError, RecursionError, AdapterError):
            oversized = True
        if oversized:
            word = "ambiguous-command" if method == "POST" else "size-limit"
            if method == "POST":
                self._failed(word)
            raise AdapterError(word) from None
        return response

    def _states(self, operation):
        states = []
        for entity in self._entities:
            raw = self._request("GET", "/api/states/" + entity, operation)
            if (not isinstance(raw, dict) or raw.get("state") not in ("on", "off")
                    or "entity_id" in raw and raw["entity_id"] != entity):
                raise AdapterError("device-unreachable")
            native = "attributes" in raw
            attrs = raw.get("attributes") if native else raw
            if not isinstance(attrs, dict):
                raise AdapterError("device-unreachable")
            # Minimize immediately, never retain entity IDs or arbitrary data.
            states.append(({k: deepcopy(attrs[k]) for k in (
                "effect", "effect_list", "supported_color_modes", "supported_features",
                "min_color_temp_kelvin", "max_color_temp_kelvin") if k in attrs},
                           native or not self._reference_profile))
        return states

    def _features(self, states):
        modes, brightness, transition = None, True, True
        minimum, maximum = 2000, 6536
        known_modes = {"onoff", "brightness", "color_temp", "hs", "xy", "rgb", "rgbw", "rgbww", "white"}
        for attrs, native in states:
            value = attrs.get("supported_color_modes", [] if native else ["hs", "color_temp"])
            features = attrs.get("supported_features", 0 if native else 32)
            if (not isinstance(value, list) or any(not isinstance(v, str) or v not in known_modes for v in value)
                    or not _integer(features, 0, 65535)):
                raise AdapterError("device-unreachable")
            supported = set(value)
            if supported & {"rgbw", "rgbww"}:
                supported.add("rgb")
            modes = supported if modes is None else modes & supported
            brightness &= bool(supported - {"onoff", "unknown"})
            transition &= bool(features & 32)
            if "color_temp" in supported:
                low = attrs.get("min_color_temp_kelvin", 2000)
                high = attrs.get("max_color_temp_kelvin", 6535 if native else 6536)
                if not _integer(low, 1, 65535) or not _integer(high, low, 65535):
                    raise AdapterError("device-unreachable")
                minimum, maximum = max(minimum, low), min(maximum, high)
        if minimum > maximum:
            modes = (modes or set()) - {"color_temp"}
        self._modes, self._brightness, self._transition = frozenset(modes or ()), brightness, transition
        self._kelvin = minimum, maximum
        self._support = Support(True, bool(self._modes & {"hs", "rgb", "color_temp"}),
                                all("effect_list" in attrs for attrs, _ in states), False)

    @staticmethod
    def _ref(selector):
        # Same namespace/exact-selector canonical mapping as the shared fake.
        if not valid_text(selector, byte_limit=96):
            raise AdapterError("size-limit")
        ref = EffectRef("ha:" + revision(["ha", selector]), selector)
        return ref

    def _list(self, states):
        selectors = None
        for attrs, _ in states:
            values = attrs.get("effect_list")
            if not isinstance(values, list) or len(values) > 512:
                raise AdapterError("size-limit")
            for value in values:
                self._ref(value)  # validate all, even outside the intersection
            selectors = set(values) if selectors is None else selectors & set(values)
        refs, lookup = [], {}
        for selector in selectors or ():
            ref = self._ref(selector)
            if ref.id in lookup and lookup[ref.id] != selector:
                raise AdapterError("size-limit")
            refs.append(ref)
            lookup[ref.id] = selector
        return tuple(sorted(refs, key=lambda ref: ref.id)), lookup

    def _current(self, states):
        if any("effect" not in attrs for attrs, _ in states):
            return (), True
        values = [attrs["effect"] for attrs, _ in states]
        refs = [self._ref(value) if value is not None else None for value in values]
        if any(value != values[0] for value in values):
            return (), True
        return (EffectCurrent("all", refs[0]),), False

    def refresh(self, surface):
        if surface not in ("health", "layout", "effect-list", "current"):
            raise AdapterError("bad-request")
        if self.config.mode == "direct" or surface == "layout":
            return  # no direct Sky endpoint or fabricated layout
        self._record("read")
        if surface == "health":
            self._obs = replace(self._obs, checked_at=self.clock().wall)
        if not self._obs.ha_bound or not self._obs.ha_authorized:
            return
        try:
            # Scheduler work is independent of the 3s HTTP control deadline.
            # Up to six passive reads must fit shared, non-burst HA budgets.
            with self._operation(window=HEALTH_REFRESH_SECONDS) as operation:
                if surface == "health":
                    self._request("GET", "/api/", operation)
                    services = self._request("GET", "/api/services", operation)
                    if isinstance(services, list):
                        light = next((s.get("services") for s in services if isinstance(s, dict)
                                      and s.get("domain") == "light"), {})
                    else:
                        light = services.get("light", {}) if isinstance(services, dict) else {}
                    supported = isinstance(light, (dict, list)) and all(s in light for s in ("turn_on", "turn_off"))
                    states = self._states(operation)
                    self._features(states)
                    self._obs = replace(self._obs, supported=supported, ha_usable=supported,
                                        ha_health=self.clock().mono)
                else:
                    states = self._states(operation)
                    supported = all("effect_list" in attrs for attrs, _ in states)
                    self._support = replace(self._support, effects=supported)
                    if not supported:
                        self._effects, self._selectors, self._effects_invalid = None, {}, False
                        self._list_failed = self._current_failed = False
                        return
                    now = self.clock()
                    current, unknown = self._current(states)
                    if surface == "effect-list":
                        items, selectors = self._list(states)
                        # The first list read includes a real current state. Later
                        # list refreshes preserve the separate current clock.
                        observed = self._effects.observed if self._effects else now
                        if self._effects:
                            current, unknown = self._effects.current, self._effects.unknown_current
                        current_failed = self._current_failed if self._effects else False
                        candidate = EffectsCache(items, current, now, observed,
                                                 failed=current_failed, unknown_current=unknown)
                    elif self._effects:
                        selectors = self._selectors
                        candidate = replace(self._effects, current=current, observed=now,
                                            failed=self._list_failed, unknown_current=unknown)
                    else:
                        return
                    require_fits(candidate.read(now).envelope(self.config.light))
                    self._check(operation)
                    self._effects, self._selectors, self._effects_invalid = candidate, selectors, False
                    if surface == "effect-list":
                        self._list_failed, self._current_failed = False, current_failed
                    else:
                        self._current_failed = False
        except AdapterError as exc:
            if exc.word == "size-limit" and surface != "health":
                self._effects_invalid, self._effects, self._selectors = True, None, {}
            elif exc.word != "stale":
                if surface == "effect-list":
                    self._list_failed = True
                elif surface == "current":
                    self._current_failed = True
                self._failed(exc.word)

    def _fields(self, colour):
        if "ct" in colour and "color_temp" in self._modes:
            return dict(color_temp_kelvin=max(self._kelvin[0], min(self._kelvin[1], round(1000000 / colour["ct"]))))
        if "hue" in colour and "hs" in self._modes:
            return dict(hs_color=[colour["hue"], colour["sat"]])
        if "rgb" in self._modes:
            return dict(rgb_color=[round(255 * c) for c in _rgb_channels(colour)])
        if "ct" in colour and "hs" in self._modes:
            hue, sat, _ = rgb_to_hsv(*_rgb_channels(colour))
            return dict(hs_color=[round(hue * 360, 1) % 360, round(sat * 100, 4)])
        raise AdapterError("unsupported")

    def _publish(self, samples, settings, effect=None):
        sent = dict(at=round(self.clock().wall, 4), route="home-assistant", **asdict(settings),
                    effect=asdict(effect) if effect else None, confirmation="response")
        if effect:
            sent["program"] = None
        public = [asdict(sample) for sample in samples]
        result = dict(sent=dict(sent, frame=revision(dict(sent=sent, samples=public))), samples=public)
        require_fits(dict(contract_version=3, light=self.config.light, frame=result))
        return result

    def _dispatch(self, service, fields, *, result=None, operation, points=()):
        self._allow()
        with self._operation() as window:
            response = self._request("POST", "/api/services/light/" + service, window,
                                     dict(entity_id=list(self._entities), **fields))
            if not isinstance(response, list) or any(not isinstance(state, dict) for state in response):
                self._failed("ambiguous-command")
                raise AdapterError("ambiguous-command")
            self._allow()  # recheck ownership as well as generation after acceptance
            self._record(operation, points)
            self._frame = deepcopy(result)
            return deepcopy(result)

    def apply_colours(self, frame: ColourFrame):
        self._allow()
        if not self._support.colour:
            raise AdapterError("unsupported")
        if not isinstance(frame, ColourFrame):
            raise AdapterError("bad-request")
        _settings(frame.settings)
        expected = tuple(f"entity:{i}" for i in range(len(self._entities)))
        if (not _number(frame.phase, 0, 1) or frame.phase == 1 or frame.layout_revision is not None
                or not isinstance(frame.samples, tuple) or not 1 <= len(frame.samples) <= MAX_FRAME_SAMPLES
                or any(not isinstance(sample, Sample) for sample in frame.samples)
                or tuple(sample.point for sample in frame.samples) != expected):
            raise AdapterError("bad-request")
        colours = [_colour(sample.colour, sample=True) for sample in frame.samples]
        if any(colour != colours[0] for colour in colours):
            raise AdapterError("bad-request")
        fields = self._fields(colours[0])
        if self._brightness:
            fields["brightness_pct"] = frame.settings.brightness
        # Softness is a curve setting, never an invented HA fade duration.
        result = self._publish(frame.samples, frame.settings)
        return self._dispatch("turn_on", fields, result=result, operation="colour", points=expected)

    def play_effect(self, effect: str, settings: PlaySettings):
        self._allow()
        _settings(settings)
        if not self._support.effects or self._effects_invalid:
            raise AdapterError("unsupported")
        if not self._effects or not self._effects.list_valid(self.clock()):
            raise AdapterError("cache-stale")
        if not isinstance(effect, str) or effect not in self._selectors:
            raise AdapterError("bad-request")
        ref = next(ref for ref in self._effects.items if ref.id == effect)
        fields = dict(effect=self._selectors[effect])
        if self._brightness:
            fields["brightness_pct"] = settings.brightness
        result = self._publish((), settings, ref)
        return self._dispatch("turn_on", fields, result=result, operation="effect")

    def set_power(self, on: bool, *, colour=None, brightness=200, transition=2):
        self._allow()
        if not self._support.on_off:
            raise AdapterError("unsupported")
        if (type(on) is not bool or not _integer(brightness, 1, 254)
                or not _number(transition, 0, 3600)):
            raise AdapterError("bad-request")
        normal = _colour(colour) if colour is not None else None
        fields = dict(transition=transition) if self._transition else {}
        if on:
            if self._brightness:
                fields["brightness_pct"] = brightness / 254 * 100
            if normal:
                fields.update(self._fields(normal))
        self._dispatch("turn_on" if on else "turn_off", fields, operation="colour" if on else "off")

    def pairing_start(self):
        self._allow()
        return PairingReply(200, True)  # no token creation, direct key or job

    def pairing_status(self):
        return bool(self.config.mode == "home-assistant" and self._obs.ha_bound and self._obs.ha_authorized)
