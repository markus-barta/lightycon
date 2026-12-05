"""Optional Sky HA-route effect mapping over the shared HA adapter.

HomeAssistantClient owns transport, admission, state/context caches and fences.
There is no second HA protocol, scheduler, authority flag or command path here.
Optional route only: HA core lametric has no light platform. An installation
must actually expose and review a Sky light entity and its providing profile;
an absent binding projects ha-unbound. Device brand never selects a profile.
"""

from dataclasses import replace

from .base import AdapterError, HAClient
from .home_assistant import HomeAssistantAdapter, _clock


class LaMetricSkyHAAdapter(HomeAssistantAdapter):
    def __init__(self, config, *, ha: HAClient, entities=None, clock=_clock, **kwargs):
        if config.adapter != "lametric-sky" or not isinstance(ha, HAClient):
            raise AdapterError("bad-request")
        # A8's initial direct route belongs to the direct Sky adapter. This
        # class may be constructed only for an explicitly selected HA route.
        if config.mode != "home-assistant" and not (config.fallback and kwargs.get("selected_fallback") is True):
            raise AdapterError("unsupported")
        if entities is not None and (not isinstance(entities, tuple) or entities != ha.binding.entities):
            raise AdapterError("bad-request")
        super().__init__(config, ha, clock=clock, **kwargs)

    invalidate = HomeAssistantAdapter.cancel

    def _cache_effects(self, states, *, include_list):
        # Sky's catalogue refresh cannot renew or replace its current selection.
        previous = self._effects
        super()._cache_effects(states, include_list=include_list)
        if include_list and previous and self._effects:
            self._effects = replace(self._effects, current=previous.current,
                                    observed=previous.observed,
                                    unknown_current=previous.unknown_current)
