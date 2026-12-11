#!/usr/bin/env python3
"""Loopback v3 composition over the real API, registry and reference adapters.

No device transports or credentials. The separate v1.1 fake remains unchanged.
See docs/fake-v3.md for scope, integration limits and the QA protocol.
"""

import argparse
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, replace
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import count
from threading import RLock
from time import monotonic

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from service.api_v3 import (APIv3, AdapterError, MemoryLibrary,
                            body_limit, encode_response, number, parse_body)
from service.adapters.base import AdapterConfig, ColourFrame, DispatchContext, DispatchResult, Layout, Sample, public_times, revision
from service.adapters.memory import Capture, ManualClock, MemoryAdapter, MemoryPairing, _mutation
from service.house import GuardObservation
from service.lights import DeviceRef, LightConfig, LightRegistry

_spec = importlib.util.spec_from_file_location("v3_network_guards", Path(__file__).with_name("lights_fake.py"))
guards = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guards)

FAULTS = frozenset(("none", "offline", "unauthorized", "throttle", "external-sync", "claim-race",
    "timeout-before-write", "timeout-after-write", "disk-before-replace", "disk-after-replace",
    "disk-directory-fsync", "layout-change", "unknown-current", "orientation-unconfirmed",
    "sync-unknown", "ha-unbound", "layout-size-limit", "cache-stale", "deadline-exceeded",
    "active-fallback", "colour-frame", "library-pending", "temporary-display-unverified",
    "owner-key-provisioned", "sky-display-unverified", "ha-sky-bound"))
_FACTORY_SOURCE = None


class CaptureRing(list):
    """Reads expire after 60s; control evidence stays since reset, within 14 KiB.

    The private dropped counter is inspectable in process, never an added wire
    key. Even a burst at one virtual instant has a fixed memory/answer bound.
    """
    def __init__(self, clock):
        super().__init__()
        self.clock, self.dropped, self.bytes = clock, 0, 0

    @staticmethod
    def size(event):
        return len(encode_response(asdict(event))) + 1

    def prune(self):
        for index in reversed(range(len(self))):
            if self[index].operation == "read" and self[index].at < self.clock().mono - 60:
                self.bytes -= self.size(self.pop(index))
                self.dropped += 1

    def check(self, *events):
        self.prune()
        controls = sum(self.size(item) for item in self if item.operation != "read")
        if controls + sum(self.size(event) for event in events) > 14336:
            raise AdapterError("size-limit")

    def append(self, event):
        self.prune()
        if event.operation != "read":
            self.check(event)
        while self.bytes + self.size(event) > 14336:
            index = next((i for i, item in enumerate(self) if item.operation == "read"), None)
            if index is None:
                if event.operation == "read":
                    self.dropped += 1
                    return
                raise AdapterError("size-limit")
            self.bytes -= self.size(self.pop(index))
            self.dropped += 1
        super().append(event)
        self.bytes += self.size(event)
        self.prune()


class FixtureAdapter(MemoryAdapter):
    """Explicit QA observations, with independently composable fault kinds.

    Shared A12 status projection always emits brightness, false for listed-only,
    unsupported or unpaired rows; true requires connection.active non-null.
    """
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.faults = set()
        self.events = CaptureRing(self.clock)
        self._initial_ha_bound = self.observe().ha_bound
        self.route_owned = lambda: False

    def refresh(self, surface, *, context=None):
        result = super().refresh(surface, context=context)
        if result.error:
            return result
        if surface == "health":
            bound = self._initial_ha_bound or (self.config.adapter == "lametric-sky" and "ha-sky-bound" in self.faults)
            self._obs = replace(self._obs, ha_bound=bound and "ha-unbound" not in self.faults)
            if "active-fallback" in self.faults:
                # This is a pre-dispatch synthetic route selection. No command
                # is repeated on another transport after an ambiguous write.
                self._obs = replace(self._obs, direct_health=None)
                if (self.config.fallback and self.truth().connection["ha_available"]
                        and not self.route_owned() and self._obs.guard_known
                        and not self._obs.external_sync and not self._obs.ambiguous
                        and not self.faults & {"offline", "throttle", "timeout-before-write", "cache-stale", "layout-size-limit"}):
                    if self.route != "home-assistant":
                        mode = self.config.mode
                        configured = self.configure_connection(mode="home-assistant", fallback=True)
                        if configured.error:
                            return configured
                        self.config = replace(self.config, mode=mode)
        if surface == "layout" and "layout-change" in self.faults and self._layout:
            geometry = deepcopy(self._layout.geometry)
            if geometry["type"] == "hue-area":
                geometry["channels"][0]["y"] = .25  # depth; screen x/z unchanged
            elif geometry["type"] == "nanoleaf":
                geometry["panels"][0]["orientation"] = 90  # square, same bounds
            elif geometry["type"] == "wled":
                geometry["segments"][0]["reverse"] = True
            self._layout = replace(self._layout, geometry=geometry)
        if surface == "layout" and "orientation-unconfirmed" in self.faults and self._layout and self.config.adapter == "nanoleaf":
            geometry = dict(self._layout.geometry, global_orientation=45)
            self._layout = replace(self._layout, geometry=geometry)
        if "unknown-current" in self.faults and self._effects:
            self._effects = replace(self._effects, unknown_current=True)
        return result

    @_mutation(passive=True)
    def refresh_guard(self):
        self.events.append(Capture(self.config.light, "read", self.clock().mono))
        observation = self.observe()
        self.guard_observation = GuardObservation(self.clock(), self.route,
            "syncing" if observation.external_sync else "sync-unknown" if not observation.guard_known else None)

    def _before_write(self, state, *, count=1):
        operation = "off" if state.get("on") is False else "effect" if state.get("effect") else "colour"
        points = tuple(sample["point"] for sample in state.get("colour") or [] if isinstance(sample, dict) and "point" in sample)
        events = [Capture(self.config.light, operation, self.clock().mono, points)]
        if self.config.adapter == "lametric-sky" and self.route == "direct" and operation == "off":
            events.append(Capture(self.config.light, "release", self.clock().mono))
        self.events.check(*events)
        return super()._before_write(state, count=count)

    def read_layout(self, *, at=None):
        result = super().read_layout(at=at)
        if result.status in ("ready", "stale") or result.reason == "orientation-unconfirmed":
            if "layout-size-limit" in self.faults:
                return Layout("unavailable", reason="size-limit")
            if "orientation-unconfirmed" in self.faults and self.config.adapter == "nanoleaf":
                return Layout("unavailable", reason="orientation-unconfirmed")
            if "cache-stale" in self.faults:
                return replace(result, status="stale")
        return result

    def effect_list_valid(self, *, at):
        return "cache-stale" not in self.faults and super().effect_list_valid(at=at)

    def read_effects(self, *, at=None):
        result = super().read_effects(at=at)
        return replace(result, status="stale") if result.status == "ready" and "cache-stale" in self.faults else result

    def _allow(self, *, recovery=False):
        if "deadline-exceeded" in self.faults:
            raise AdapterError("deadline-exceeded")
        return super()._allow(recovery=recovery)

    def pairing_start(self, *, context=None):
        if not self.config.listed_only and "deadline-exceeded" in self.faults:
            return DispatchResult("not-sent", error="deadline-exceeded")
        return super().pairing_start(context=context)


def factory_catalogue(at):
    """Convert factory DATA only; never execute the legacy animation branch."""
    global _FACTORY_SOURCE
    if _FACTORY_SOURCE is None:
        _FACTORY_SOURCE = guards.load_services()[0]
    source = _FACTORY_SOURCE.catalogue(at)
    result = []
    for item in source:
        value = deepcopy(item)
        value.pop("targets", None)  # v2 factory data; v3 maps have separate authority
        old_kind = value["kind"]
        value.update(transition=value.get("transition", 0 if old_kind in ("steps", "still") else 100),
                     plays=value.get("plays", "pingpong" if old_kind == "swing" else "loop"),
                     direction=value.get("direction", "forward"), edited=False)
        if old_kind not in ("still", "moving"):
            value["kind"] = "moving"
            colours = ([dict(hue=h, sat=100) for h in (0, 90, 180, 270)] if old_kind == "ring"
                       else value["colours"])
            divisor = len(colours) - 1 if old_kind == "swing" else len(colours)
            value["colours"] = [dict(colour, position=round(i / divisor, 4)) for i, colour in enumerate(colours)]
        result.append(value)
    return result


class FakeLibrary(MemoryLibrary):
    """Exercise real isolated fsync/replace boundaries; not the production store.

    The private file contains the stand-in's state, not a claimed storage-v3
    migration. Only the merged library worker owns that storage format.
    """
    def __init__(self, programs, directory):
        super().__init__(programs)
        self.directory = Path(directory)
        self.fault = None
        self.repair_pending = False
        self.writes = []
        self.pending_fixture = False
        self.clock = None

    def view(self):
        value = super().view()
        value["library_pending"] |= self.pending_fixture
        if self.clock:
            seasons = {p["id"]: p["season"] for p in factory_catalogue(self.clock().wall)}
            for entry in value["programs"] + value["hidden_programs"]:
                if entry["id"] in seasons:
                    entry["season"] = seasons[entry["id"]]
        return value

    def _save(self, value, fault=None):
        fd, path = tempfile.mkstemp(prefix="candidate-", dir=self.directory)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as stream:
                # Snapshots have their independent 2 MiB bound.
                data = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
                if len(data) > 2097152:
                    raise OSError()
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
                self.writes.append("file-fsync")
            if fault == "disk-before-replace":
                raise OSError()
            os.replace(path, self.directory / "snapshot.json")
            self.writes.append("replace")
            if fault == "disk-after-replace":
                raise OSError()
            directory = os.open(self.directory, os.O_RDONLY)
            try:
                if fault == "disk-directory-fsync":
                    raise OSError()
                os.fsync(directory)
                self.writes.append("directory-fsync")
            finally:
                os.close(directory)
        finally:
            # This exact temporary pathname was exclusively created above.
            if os.path.exists(path):
                os.unlink(path)

    def commit(self, candidate, *, expect, deadline, clock):
        if expect is not None and expect != self.state["library_revision"]:
            raise AdapterError("stale")
        if self.repair_pending:
            raise AdapterError("persistence-failed")
        if self.state["library_revision"] >= 9007199254740991:
            raise AdapterError("bad-request")
        before = deepcopy(self.state)
        staged = deepcopy(candidate)
        staged["library_revision"] = before["library_revision"] + 1
        staged["library_pending"] = False
        self.state["library_pending"] = True
        try:
            if clock().mono >= deadline:
                raise OSError()
            self._save(staged, self.fault)
            if clock().mono >= deadline:
                raise OSError()
        except Exception:
            self.state = before
            try:
                self._save(before)
            except Exception:
                self.repair_pending = True
            raise AdapterError("persistence-failed") from None
        finally:
            self.state["library_pending"] = False
        self.state = staged


class Runtime:
    def __init__(self, *, allowed_hosts=("127.0.0.1", "localhost")):
        guards.guard_environment()
        self.temporary = tempfile.TemporaryDirectory(prefix="lightycon-v3-")
        os.chmod(self.temporary.name, 0o700)
        self.allowed_hosts = tuple(allowed_hosts)
        self.control_permit = RLock()
        self.reset()

    def reset(self):
        if hasattr(self, "state_directory"):
            self.state_directory.cleanup()
        self.state_directory = tempfile.TemporaryDirectory(prefix="state-", dir=self.temporary.name)
        self.clock = ManualClock()
        self.pairing = MemoryPairing(self.clock, lambda owner, material, *, deadline, is_current:
                                     is_current() and self.clock().mono < deadline)
        configs = []
        inventory = (("pendant", "pendant", False), ("area", "hue", False),
                     ("panels", "nanoleaf", False), ("panels-listed", "nanoleaf", True),
                     ("sky", "lametric-sky", False), ("strip", "wled", False), ("strip-listed", "wled", True))
        for i, (light, adapter, listed) in enumerate(inventory, 1):
            refs = (DeviceRef("mac", f"02:00:00:00:00:{i:02x}"),)
            if light == "pendant":
                refs += (DeviceRef("mac", "02:00:00:00:01:01"),)
            config = AdapterConfig(light, adapter, "direct",
                                   listed_only=listed, house_enabled=True, credential_owner="reference-" + light)
            configs.append(LightConfig(config, "Reference " + light, {"pendant": "pendant", "hue": "hue-area", "wled": "wled"}.get(adapter, "effects"), refs, (light,)))
        def factory(config):
            adapter = FixtureAdapter(config, clock=self.clock, pairing=self.pairing,
                                     direct_authorized=config.adapter != "lametric-sky",
                                     ha_bound=config.adapter not in ("pendant", "lametric-sky"),
                                     verified_direct=True, temporary_display_verified=True)
            for surface in ("health", "layout", "effect-list", "current"):
                result = adapter.refresh(surface, context=DispatchContext(self.clock().mono + 2, lambda: True))
                if result.error:
                    raise AdapterError(result.error)
            if config.adapter == "hue":
                result = adapter.refresh_guard(context=DispatchContext(self.clock().mono + 2, lambda: True))
                if result.error:
                    raise AdapterError(result.error)
            return adapter
        self.registry = LightRegistry(tuple(configs), factory)
        self.library = FakeLibrary(factory_catalogue(self.clock().wall), self.state_directory.name)
        self.library.clock = self.clock
        identifiers = count(1)
        api = APIv3(self.registry, self.library, clock=self.clock,
                    read_guard=lambda light, *, at: getattr(self.registry.get(light).adapter, "guard_observation", None),
                    allowed_hosts=self.allowed_hosts, id_factory=lambda: "mine-" + format(next(identifiers), "016x"))
        api.fake_faults = {}  # A13: this fixture's faults, read with its API
        self._keyed_waits_for_control(api)
        self.api = api
        for light in self.registry:
            lid = light.config.adapter.light
            light.adapter.route_owned = lambda lid=lid: self.api.playbacks[lid]["running"]
        self.faults = self.api.fake_faults
        self.disk_faults = {}
        self.next_health, self.next_static, self.next_guard = 10, 300, 1
        self.due = set()

    def close(self):
        self.state_directory.cleanup()
        self.temporary.cleanup()

    def capture(self):
        for light in self.registry:
            light.adapter.events.prune()
        events = [dict(light=e.light, operation=e.operation, at=e.at, points=list(e.points)) for light in self.registry for e in light.adapter.events]
        # Stable controller order resolves simultaneous observations.
        return public_times(dict(events=sorted(events, key=lambda e: e["at"])))

    def _refresh(self, adapter, surface):
        context = DispatchContext(self.clock().mono + 2, lambda: True)
        if surface == "reconcile":
            quarantine = adapter.snapshot().quarantine
            if quarantine is None:
                self.due.discard((adapter.config.light, surface))
                return DispatchResult("accepted")
            result = adapter.reconcile(epoch=quarantine.epoch, context=context)
            if result.error == "deadline-exceeded":
                self.due.add((adapter.config.light, surface))
            else:
                self.due.discard((adapter.config.light, surface))
            return result
        result = (adapter.refresh_guard(context=context) if surface == "guard"
                  else adapter.refresh(surface, context=context))
        key = (adapter.config.light, surface)
        if result.outcome == "not-sent":
            self.due.add(key)
        else:
            self.due.discard(key)
        if surface == "current" and not result.error:
            quarantine = adapter.snapshot().quarantine
            if quarantine:
                reconciled = adapter.reconcile(epoch=quarantine.epoch, context=context)
                if reconciled.error == "deadline-exceeded":
                    # Do not repeat an already-successful current read at 1 Hz.
                    self.due.add((adapter.config.light, "reconcile"))
        return result

    def _observe_tick(self, static=False):
        for light in self.registry:
            for surface in (("layout", "effect-list") if static else ("health", "current")):
                self._refresh(light.adapter, surface)

    def advance(self, seconds):
        end = self.clock().mono + seconds
        while min(self.next_health, self.next_static, self.next_guard) <= end:
            # Observations in an idle interval have no intermediate consumer.
            # Keep the last observation of each surface plus the complete read
            # retention window before the next timer/end. Never skip due work
            # or reconciliation, whose first eligible tick matters. A13: a look
            # a keyed Start's final step left queued (its light was busy) is due
            # work too. Keyed Starts never overlap this (control_permit), and
            # only they create such a look, in the current api.intents.
            if (not self.due and not any(entry.adapter.snapshot().quarantine for entry in self.registry)
                    and not self.a13_look_queued()):
                timers = [self.clock().mono + p["ends_at"] - self.clock().wall
                          for p in self.api.playbacks.values() if p["running"] and p["ends_at"] is not None]
                cutoff = min([end] + timers) - 60
                for name, period in (("next_health", 10), ("next_static", 300), ("next_guard", 1)):
                    due = getattr(self, name)
                    if due < cutoff:
                        setattr(self, name, due + math.floor((cutoff - due) / period) * period)
            target = min(self.next_health, self.next_static, self.next_guard)
            self.clock.advance(target - self.clock().mono)
            if self.next_static == target:
                self._observe_tick(True)
                self.next_static += 300
            if self.next_health == target:
                self._observe_tick()
                self.next_health += 10
            if self.next_guard == target:
                # Explicit synthetic guard observations; passive GETs never renew.
                pending = tuple(self.due)
                for light, surface in pending:
                    self._refresh(self.registry.get(light).adapter, surface)
                for entry in self.registry:
                    if entry.config.adapter.adapter == "hue":
                        self._refresh(entry.adapter, "guard")
                self.next_guard += 1
            self.timers()
        self.clock.advance(end - self.clock().mono)
        self.timers()

    def a13_look_queued(self):
        """A13: whether a timer look a keyed Start's final step left is queued
        in the current api.intents for its light's current generation."""
        api = self.api
        return any("timer_look" in intent and intent["generation"] == api.generations[lid]
                   for lid, intent in list(api.intents.items()))

    def timers(self):
        self.drain_intents(a13=True)  # advance holds control_permit
        with self.api.lock:
            for lid, p in self.api.playbacks.items():
                if p["running"] and p["ends_at"] is not None and self.clock().wall >= p["ends_at"]:
                    look = p["settings"]["end"]
                    self.api.clear(lid, self.clock(), "timer", look)
                    try:
                        self.api.preflight(lid, stop=True)
                        prefs = self.api._playback(lid, self.clock())
                        self.api.dispatch(lid, lambda context: self.registry.get(lid).adapter.set_power(
                            look == "default", colour=prefs["favourites"][int(prefs["chosen"]) - 1]["colour"]
                            if look == "default" else None, stop=True, **self.api.look_brightness(lid), context=context))
                    except AdapterError:
                        pass  # no retry/replay; the timer remains locally ended

    def _keyed_waits_for_control(self, api):
        """A13: a keyed Start's final step never overlaps a control action
        (advance or reset). Having entered its API at receipt (its time,
        deadline and counter are an ordinary Start's), it takes control_permit
        right after its controller wait, never holding api.lock, within the same
        deadline (the real time spent waiting counts too), until its action
        ends. Lock order: controller permit, control_permit, api.lock."""
        controller_permit = api._controller_permit

        @contextmanager
        def controller_then_control(owner, deadline, *, look=False, conditional=False):
            started = monotonic()
            with controller_permit(owner, deadline, look=look, conditional=conditional):
                if not conditional:
                    yield
                    return
                remaining = deadline - api.clock().mono - (monotonic() - started)
                if not self.control_permit.acquire(timeout=max(0, remaining)):
                    raise AdapterError("deadline-exceeded")
                try:
                    yield
                finally:
                    self.control_permit.release()
        api._controller_permit = controller_then_control

    def drain_intents(self, *, a13=False):
        """Synthetic engine: guarded looks/effect joins after POST and each tick.

        No curve evaluator: colour scenes stay as accepted engine intents. Busy
        owners stay due without making a library request wait for transport.
        """
        # One fixture for the whole drain (a concurrent reset replaces self.api
        # and self.registry): its API and that API's own registry, so permits,
        # lock, dispatch and looks stay one fixture's.
        api = self.api
        for entry in api.registry:
            adapter = entry.adapter
            permit = api.controller_permits[adapter.config.credential_owner]
            if not permit.acquire(blocking=False):
                continue
            try:
                with adapter._admission:
                    if adapter._transport_busy or adapter._look_waiters:
                        continue
                if not api.lock.acquire(blocking=False):
                    continue
                try:
                    lid = adapter.config.light
                    intent = api.intents.get(lid)
                    if a13 and intent and "timer_look" in intent:  # only under control_permit
                        # A13: the look a conditional Start's final step left,
                        # coloured at expiry; once, generation-fenced, no retry.
                        del api.intents[lid]
                        if intent["generation"] == api.generations[lid]:
                            try:
                                api.preflight(lid, stop=True)
                                brightness = api.look_brightness(lid)  # under api.lock, as Runtime.paint()
                                api.dispatch(lid, lambda context: adapter.set_power(
                                    intent["timer_look"] == "default", colour=intent["colour"]
                                    if intent["timer_look"] == "default" else None, stop=True,
                                    **brightness, context=context))
                            except AdapterError:
                                pass  # no retry/replay
                    api.collect_house_intents(light=lid)
                    api.update_effect_brightness(lid)
                    if (adapter.config.adapter == "lametric-sky" and adapter.route == "direct"
                            and api.playbacks[lid]["running"] and adapter._sky_restore is not None):
                        try:
                            api.dispatch(lid, lambda context: adapter.resume_display(context=context))
                        except AdapterError as error:
                            api.fail_playback(lid, error.word)
                finally:
                    api.lock.release()
            finally:
                permit.release()

    def control(self, value):
        if value == {"action": "reset"}:
            self.reset()
            return
        if value.keys() == {"action", "seconds"} and value["action"] == "advance" and number(value["seconds"], 0, 86400):
            self.advance(value["seconds"])
            return
        if value.keys() == {"action", "light"} and value["action"] == "button":
            adapter = self.registry.require_control(value["light"]).adapter
            if adapter.config.mode != "direct" or adapter.config.adapter not in ("hue", "nanoleaf"):
                raise AdapterError("bad-request")
            self.pairing.complete(adapter.config.credential_owner)
            for surface in ("health", "layout", "effect-list", "current"):
                self._refresh(adapter, surface)
            return
        if value.keys() != {"action", "light", "kind"} or value["action"] != "fault" or value["kind"] not in FAULTS:
            raise AdapterError("bad-request")
        adapter = self.registry.get(value["light"]).adapter
        fault = value["kind"]
        if fault in ("owner-key-provisioned", "sky-display-unverified", "ha-sky-bound"):
            self.registry.require_control(value["light"])
            if adapter.config.adapter != "lametric-sky":
                raise AdapterError("bad-request")
        if fault.startswith("disk-"):
            self.library.fault = fault  # failure stage is global, clearance is per injector
            self.library.fault_light = value["light"]
            key = (value["light"], fault)
            self.disk_faults.pop(key, None)
            self.disk_faults[key] = True
            return
        if fault == "library-pending":
            self.library.pending_fixture = True
            return
        if fault == "colour-frame":
            self.colour_fixture(value["light"])
            return
        if fault == "none":
            adapter.faults.clear()
        else:
            adapter.faults.add(fault)
        if fault == "none":
            self.disk_faults = {key: active for key, active in self.disk_faults.items() if key[0] != value["light"]}
            self.library.fault = next(reversed(self.disk_faults), (None, None))[1]
            self.library.pending_fixture = False
        self.faults[value["light"]] = adapter.faults
        faults = adapter.faults
        adapter.temporary_display_verified = "temporary-display-unverified" not in faults
        adapter.sky_display_verified = "sky-display-unverified" not in faults
        if adapter.config.adapter == "lametric-sky" and fault == "owner-key-provisioned":
            adapter._obs = replace(adapter._obs, direct_paired=True)
        adapter.fault(offline=bool(faults & {"offline", "throttle", "timeout-before-write"}),
            unauthorized="unauthorized" in faults, external_sync=bool(faults & {"external-sync", "claim-race"}),
            guard_known="sync-unknown" not in faults, ambiguous="timeout-after-write" in faults)
        for surface in ("health", "layout", "effect-list", "current"):
            if "timeout-after-write" in faults and surface == "current":
                continue  # initial quarantine; next successful state tick reconciles
            self._refresh(adapter, surface)
        if adapter.config.adapter == "hue":
            self._refresh(adapter, "guard")
        truth = adapter.truth()
        if value["light"] == "pendant" and faults & {"offline", "throttle", "timeout-before-write"}:
            self.api.playbacks["pendant"]["lamps"] = dict(up="offline", down="offline")
        if (not adapter.config.listed_only and self.api.playbacks[value["light"]]["running"]
                and truth.state != "ready"):
            with self.api.lock:
                self.api.fail_playback(value["light"], truth.connection["blocked"] or "device-unreachable")

    def colour_fixture(self, light):
        """One fixed typed command/receipt for reader QA, not an animation engine."""
        with self.api.lock:
            adapter = self.registry.require_control(light).adapter
            scene = self.api.playbacks[light]["settings"]["program"]
            self.api.scene(scene, visible=True)
            self.api.preflight(light, scene=scene)
            self.api.begin(light, self.clock(), scene=scene)
            if adapter.route == "home-assistant":
                points = ["entity:0", "entity:1"] if light == "pendant" else ["entity:0"]
            else:
                points = [p["id"] for p in adapter.read_layout().path["points"]]
            # Fixed normalized test samples; no alternate curve evaluator.
            samples = tuple(Sample(point, {"ct": 370}) for point in points)
            result = self.api.dispatch(light, lambda context: adapter.apply_colours(
                ColourFrame(0, self.api.play_settings(light), samples, adapter.read_layout().revision), context=context)).frame
            if result is None:
                raise AdapterError("internal")
            p = self.api.playbacks[light]
            if light == "pendant":
                settings = asdict(self.api.play_settings(light))
                p["now"]["sent"] = dict(up={"ct": 370}, down={"ct": 370}, **settings)
                p["lamps"] = dict(up="online", down="online")
            else:
                p["now"]["sent"] = result["sent"]
            p["now"]["interval"] = 1
            self.api.house.detach(light)

    def handle(self, request, *, receipt_clock=None):
        path = request.get("path")
        if path not in ("/__fake/control", "/__fake/capture"):
            api, keyed = self.api, False  # A13: a keyed Start runs on this one fixture throughout
            if request.get("method") == "POST" and path in ("/api/start", "/api/stop", "/api/effects/play", "/api/pairing/start"):
                try:
                    body = parse_body(request.get("body", b"{}"), empty=True)
                    light = body.get("light", "pendant")
                    keyed = path == "/api/start" and "expect_playback" in body
                    if "expect_playback" in body and not isinstance(light, str):
                        pass  # A13: the API refuses it (400), consuming its counter
                    elif keyed:
                        # A13: its receipt time in its fixture's clock frame (a
                        # reset may have replaced the clock that stamped it), and
                        # its fixture's fault, registry and clock.
                        if receipt_clock not in (None, api.clock) and "received_at" in request:
                            request = dict(request, received_at=api.clock().mono
                                           - (receipt_clock().mono - request["received_at"]))
                        if ("deadline-exceeded" in api.fake_faults.get(light, set())
                                and not api.registry.get(light).config.adapter.listed_only):
                            request = dict(request, received_at=api.clock().mono - 3)
                    elif "deadline-exceeded" in self.faults.get(light, set()) and not self.registry.get(light).config.adapter.listed_only:
                        request = dict(request, received_at=self.clock().mono - 3)
                except AdapterError:
                    pass
            reply = api.handle(request)
            if request.get("method") == "POST":
                # The engine may advance now, but the reply remains the API's
                # commit-time snapshot. A subsequent GET sees this dispatch.
                # A13: only a drain under control_permit sends an A13 look: a
                # keyed Start's, if no control action holds it (else the look
                # stays queued as due work for its tick). Others never take it.
                if keyed and self.control_permit.acquire(blocking=False):
                    try:
                        self.drain_intents(a13=True)
                    finally:
                        self.control_permit.release()
                else:
                    self.drain_intents()
            return reply
        headers = self.api._boundary(request)
        if not headers:
            return 403, {"error": "bad-request"}
        try:
            if path == "/__fake/capture" and request["method"] == "GET":
                value = self.capture()
                encode_response(value)
                return 200, value
            if path != "/__fake/control" or request["method"] != "POST":
                return 404, {"error": "bad-request"}
            if headers.get("x-farbspiel") != ["1"]:
                return 403, {"error": "bad-request"}
            body = request.get("body", b"")
            lengths = headers.get("content-length", [])
            if (headers.get("content-type") != ["application/json"] or "transfer-encoding" in headers
                    or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,4}", lengths[0]) or int(lengths[0]) != len(body)):
                raise AdapterError("bad-request")
            value = parse_body(body)
            with self.control_permit:
                self.control(value)
                self.drain_intents(a13=True)
            return 200, {"ok": True}
        except (AdapterError, TypeError, KeyError) as exc:
            word = exc.word if isinstance(exc, AdapterError) else "bad-request"
            return AdapterError(word).status, {"error": word}


class Handler(BaseHTTPRequestHandler):
    server_version = "LightyconFakeV3"
    sys_version = ""

    def log_message(self, *args):
        pass

    def send_error(self, code, message=None, explain=None):
        self.reply(400 if code == 414 else code, {"error": "bad-request"})

    def reply(self, code, value):
        self.close_connection = True
        try:
            body = encode_response(value)
            self.connection.settimeout(3)
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (OSError, AdapterError):
            return

    def handle_api(self):
        runtime = self.server.runtime
        request = dict(method=self.command, path=self.path, peer=self.client_address[0],
                       headers=list(self.headers.raw_items()), body=b"")
        try:
            headers = runtime.api._boundary(request)
            if not headers:
                self.reply(403, {"error": "bad-request"})
                return
            if self.command == "POST":
                if headers.get("x-farbspiel") != ["1"]:
                    self.reply(403, {"error": "bad-request"})
                    return
                # Bound BEFORE read, including unrecognized routes and QA.
                lengths = self.headers.get_all("Content-Length", [])
                limit = body_limit(self.path)
                if self.headers.get_all("Transfer-Encoding", []) or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1," + ("5" if limit == 16384 else "4") + "}", lengths[0]):
                    raise AdapterError("bad-request")
                if int(lengths[0]) > limit:
                    raise AdapterError("size-limit")
                self.connection.settimeout(3)
                request["body"] = self.rfile.read(int(lengths[0]))
                if len(request["body"]) != int(lengths[0]):
                    raise AdapterError("bad-request")
            clock = runtime.clock
            request["received_at"] = clock().mono
            code, value = runtime.handle(request, receipt_clock=clock)
            self.reply(code, value)
        except AdapterError as exc:
            self.reply(exc.status, exc.body())
        except OSError:
            self.reply(400, {"error": "bad-request"})
        except Exception:
            self.reply(500, {"error": "internal"})

    do_GET = do_POST = do_OPTIONS = do_HEAD = do_PUT = do_PATCH = do_DELETE = do_TRACE = handle_api


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address=("127.0.0.1", 0)):
        host = guards.loopback(address[0])
        guards.guard_environment()
        guards.guard_network()
        super().__init__((host, address[1]), Handler)
        port = self.server_address[1]
        self.runtime = Runtime(allowed_hosts=(host, "localhost", f"{host}:{port}", f"localhost:{port}"))

    def server_close(self):
        if hasattr(self, "runtime"):
            self.runtime.close()
        super().server_close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", default="127.0.0.1", type=guards.loopback)
    parser.add_argument("--port", type=int, default=0)
    options = parser.parse_args()
    try:
        with Server((options.bind, options.port)) as server:
            print(json.dumps(dict(contract_version=3, port=server.server_address[1])), flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    except ValueError:
        print("real service environment is set; use an isolated test environment", file=sys.stderr)
        return 1
    except OSError:
        print("fake loopback server unavailable", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
