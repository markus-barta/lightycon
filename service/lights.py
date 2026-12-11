"""Configuration-only v3 registry; no discovery, enrollment or controller startup.

Playback comes from the controller's single locked snapshot. This module does
not implement house actions, overlays, persistence or the HTTP status route.
"""

from copy import deepcopy
from dataclasses import dataclass, field
import re
from typing import Callable, Mapping

from .adapters.base import Adapter, AdapterConfig, AdapterError, Moment, require_fits, valid_text

KINDS = {"pendant": "pendant", "hue": "hue-area", "nanoleaf": "effects",
         "lametric-sky": "effects", "wled": "wled"}
PENDANT_PLAYBACK_KEYS = frozenset(("running", "started_at", "ends_at", "last_end", "settings",
                                  "now", "lamps", "mqtt", "favourites", "chosen"))
OTHER_PLAYBACK_KEYS = (PENDANT_PLAYBACK_KEYS - {"lamps", "mqtt"}) | {"playing"}
SETTINGS_KEYS = frozenset(("light", "program", "round", "brightness", "offset", "duration",
                           "end", "transition", "plays", "direction"))


@dataclass(frozen=True)
class DeviceRef:
    type: str
    value: str

    def public(self):
        return {self.type: self.value}

    def valid(self, pendant):
        if self.type == "mac":
            return bool(re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", self.value))
        if self.type == "ieee":
            return bool(re.fullmatch(r"0x[0-9a-f]{16}", self.value))
        return pendant and self.type == "z2m" and valid_text(self.value, scalar_limit=128)


@dataclass(frozen=True)
class LightConfig:
    adapter: AdapterConfig
    name: str
    kind: str
    devices: tuple[DeviceRef, ...]
    # Reviewed private destinations across direct/HA routes, never public IDs.
    # Include every underlying output, including Hue area members/HA aliases.
    physical_outputs: tuple[str, ...] = field(repr=False)

    def validate(self):
        pendant = self.kind == "pendant"
        if (self.adapter.adapter not in KINDS or self.kind != KINDS[self.adapter.adapter]
                or not re.fullmatch(r"[a-z0-9-]{1,24}", self.adapter.light)
                or pendant != (self.adapter.light == "pendant")
                or self.adapter.mode not in ("direct", "home-assistant")
                or not valid_text(self.name, scalar_limit=64) or len(self.devices) != (2 if pendant else 1)
                or len(set(self.devices)) != len(self.devices)
                or any(not ref.valid(pendant) or not pendant and ref.type != "mac" for ref in self.devices)
                or not self.physical_outputs or len(set(self.physical_outputs)) != len(self.physical_outputs)
                or any(not isinstance(output, str) or not output for output in self.physical_outputs)
                or any(type(flag) is not bool for flag in (self.adapter.listed_only, self.adapter.house_enabled,
                                                          self.adapter.fallback))):
            raise AdapterError("bad-request")


@dataclass(frozen=True)
class Light:
    config: LightConfig
    adapter: Adapter


class LightRegistry:
    def __init__(self, configs: tuple[LightConfig, ...], factory: Callable[[AdapterConfig], Adapter]):
        # Validate the ENTIRE inventory before constructing any adapter.
        if not 1 <= len(configs) <= 16:
            raise AdapterError("bad-request")
        ids, physical, refs = set(), set(), {}
        for config in configs:
            config.validate()
            identity = config.adapter.light
            if identity in ids or physical.intersection(config.physical_outputs):
                raise AdapterError("bad-request")
            ids.add(identity)
            physical.update(config.physical_outputs)
            for ref in config.devices:
                previous = refs.get(ref)
                # Hue bridge ref sharing requires disjoint explicit outputs.
                if previous is not None and not (previous == config.kind == "hue-area"):
                    raise AdapterError("bad-request")
                refs[ref] = config.kind
        if "pendant" not in ids:
            raise AdapterError("bad-request")
        ordered = sorted(configs, key=lambda config: (config.adapter.light != "pendant", config.adapter.light))
        self._lights = {config.adapter.light: Light(config, factory(config.adapter)) for config in ordered}
        if any(light.adapter.config != light.config.adapter for light in self._lights.values()):
            raise AdapterError("bad-request")

    def get(self, light="pendant") -> Light:
        if not isinstance(light, str) or light not in self._lights:  # never hash a malformed JSON value
            raise AdapterError("bad-request")
        return self._lights[light]

    def __iter__(self):
        return iter(self._lights.values())

    def require_control(self, light="pendant") -> Light:
        entry = self.get(light)
        if entry.config.adapter.listed_only:
            raise AdapterError("listed-only")
        return entry

    def status_entries(self, playbacks: Mapping[str, dict], *, at: Moment) -> list[dict]:
        """Caller holds the controller snapshot lock across this whole method."""
        if set(playbacks) != set(self._lights):
            raise AdapterError("bad-request")
        return [build_light_entry(light, playbacks[light.config.adapter.light], at=at) for light in self]

    # TODO house worker: service/house.py consumes this ordered registry and
    # require_control; implement run leases and skipped/listed-only there.
    # TODO overlay worker: service/layout_overlay.py composes validated direct
    # geometry with durable overlays; never mutate adapter membership here.
    # TODO controller integration: reserve complete worst-case status/create/
    # house wrappers before activation, then compose aliases from entries[0].


def build_light_entry(light: Light, playback: dict, *, at: Moment) -> dict:
    """Exact §2 Light keys. Controller supplies already validated playback.

    Do not call independently for pendant aliases: copy them from this entry.
    No observation refresh, fallback selection or playback mutation happens here.
    """
    config, adapter = light.config, light.adapter
    pendant = config.kind == "pendant"
    if (playback.keys() != (PENDANT_PLAYBACK_KEYS if pendant else OTHER_PLAYBACK_KEYS)
            or not isinstance(playback.get("settings"), dict)
            or playback["settings"].keys() != SETTINGS_KEYS
            or playback["settings"]["light"] != config.adapter.light):
        raise AdapterError("bad-request")
    truth = adapter.truth(at=at)
    result = dict(id=config.adapter.light, name=config.name, kind=config.kind,
                  adapter=config.adapter.adapter, mode=config.adapter.mode,
                  devices=[ref.public() for ref in config.devices], paired=truth.paired,
                  reachable=truth.reachable, state=truth.state,
                  house_enabled=config.adapter.house_enabled and not config.adapter.listed_only,
                  connection=deepcopy(truth.connection), capabilities=adapter.capabilities(at=at).public(),
                  layout=adapter.read_layout(at=at).summary(), effects=adapter.read_effects(at=at).summary(),
                  playback=deepcopy(playback))
    # A12 cross-field invariants use this row's truth, even if a later adapter
    # capability snapshot observes a route change. Shared by runtime and fake.
    result["capabilities"]["brightness"] = bool(result["capabilities"]["brightness"]
        and truth.state not in ("listed-only", "unsupported", "unpaired")
        and truth.connection["active"] is not None)
    require_fits(result)
    return result
