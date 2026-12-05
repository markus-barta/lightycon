"""Sky effect mapping and direct-mode refusal over the shared HA adapter.

HomeAssistantClient owns transport, admission, state/context caches and fences.
There is no second HA protocol, scheduler, authority flag or command path here.
Optional route only: HA core lametric has no light platform. An installation
must actually expose and review a Sky light entity and its providing profile;
an absent binding projects ha-unbound. Device brand never selects a profile.
"""

from dataclasses import replace

from .base import AdapterError, HAClient, Layout
from .home_assistant import HomeAssistantAdapter, _clock


class LaMetricSkyHAAdapter(HomeAssistantAdapter):
    def __init__(self, config, *, ha: HAClient, entities=None, clock=_clock, **kwargs):
        if config.adapter != "lametric-sky" or not isinstance(ha, HAClient):
            raise AdapterError("bad-request")
        if entities is not None and (not isinstance(entities, tuple) or entities != ha.binding.entities):
            raise AdapterError("bad-request")
        super().__init__(replace(config, mode="home-assistant"), ha, clock=clock, **kwargs)
        self.config = config
        if config.mode == "direct":
            self._obs = replace(self._obs, selected="direct", supported=False)

    invalidate = HomeAssistantAdapter.cancel

    def refresh(self, surface):
        if surface not in ("health", "layout", "effect-list", "current"):
            raise AdapterError("bad-request")
        if self.config.mode != "direct":
            super().refresh(surface)

    def _allow(self):
        if self.config.listed_only:
            raise AdapterError("listed-only")
        if self.config.mode == "direct":
            raise AdapterError("unsupported")
        super()._allow()

    def read_layout(self, *, at=None):
        return Layout("unsupported", reason="not-supported" if self.config.mode == "direct"
                      else "home-assistant")

    def pairing_start(self):
        if self.config.listed_only:
            raise AdapterError("listed-only")
        if self.config.mode == "direct":
            raise AdapterError("unsupported")
        return super().pairing_start()

    def pairing_status(self):
        return self.config.mode != "direct" and super().pairing_status()

    def _cache_effects(self, states, *, include_list):
        # Sky's catalogue refresh cannot renew or replace its current selection.
        previous = self._effects
        super()._cache_effects(states, include_list=include_list)
        if include_list and previous and self._effects:
            self._effects = replace(self._effects, current=previous.current,
                                    observed=previous.observed,
                                    unknown_current=previous.unknown_current)
