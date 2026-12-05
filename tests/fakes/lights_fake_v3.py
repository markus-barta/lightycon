#!/usr/bin/env python3
"""Loopback v3 composition over the real API, registry and reference adapters.

No device transports or credentials. The separate v1.1 fake remains unchanged.
See docs/fake-v3.md for scope, integration limits and the QA protocol.
"""

import argparse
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

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from service.api_v3 import (APIv3, AdapterError, MemoryLibrary, RECIPE_KEYS, HOUSE_REASONS,
                            body_limit, encode_response, number, parse_body)
from service.adapters.base import AdapterConfig, ColourFrame, Layout, Sample, public_times, revision
from service.adapters.memory import ManualClock, MemoryAdapter, MemoryPairing
from service.lights import DeviceRef, LightConfig, LightRegistry

_spec = importlib.util.spec_from_file_location("v3_network_guards", Path(__file__).with_name("lights_fake.py"))
guards = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guards)

FAULTS = frozenset(("none", "offline", "unauthorized", "throttle", "external-sync", "claim-race",
    "timeout-before-write", "timeout-after-write", "disk-before-replace", "disk-after-replace",
    "disk-directory-fsync", "layout-change", "unknown-current", "orientation-unconfirmed",
    "sync-unknown", "ha-unbound", "layout-size-limit", "cache-stale", "deadline-exceeded",
    "active-fallback", "colour-frame", "library-pending"))
_FACTORY_SOURCE = None


class CaptureRing(list):
    """Recent 60 seconds, at most 14 KiB per light; exact public event shape.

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
        while self and (self[0].at < self.clock().mono - 60 or self.bytes > 14336):
            self.bytes -= self.size(self.pop(0))
            self.dropped += 1

    def append(self, event):
        super().append(event)
        self.bytes += self.size(event)
        self.prune()


class FixtureAdapter(MemoryAdapter):
    """Explicit QA observations, with independently composable fault kinds."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.faults = set()
        self.events = CaptureRing(self.clock)
        self._initial_ha_bound = self.observe().ha_bound
        self.route_owned = lambda: False

    def refresh(self, surface):
        super().refresh(surface)
        if surface == "health":
            self._obs = replace(self._obs, ha_bound=self._initial_ha_bound and "ha-unbound" not in self.faults)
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
                        self.configure_connection(mode="home-assistant", fallback=True)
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

    def read_layout(self, *, at=None):
        result = super().read_layout(at=at)
        if result.status in ("ready", "stale"):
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

    def _allow(self, *, safe=False):
        if "deadline-exceeded" in self.faults:
            raise AdapterError("deadline-exceeded")
        return super()._allow(safe=safe)

    def pairing_start(self):
        if not self.config.listed_only and "deadline-exceeded" in self.faults:
            raise AdapterError("deadline-exceeded")
        return super().pairing_start()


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


class FakeLayouts:
    """Square-strip fixture overlay seam; general geometry belongs to its worker."""
    def read(self, api, light, at):
        device = api.registry.get(light).adapter.read_layout(at=at)
        overlay = api.library.view()["layout_overlays"].get(light)
        return self.compose(device, overlay)

    def compose(self, device, overlay):
        if not overlay or device.path is None:
            return device
        geometry, path = deepcopy(device.geometry), deepcopy(device.path)
        base = revision(dict(geometry=geometry))
        if overlay["base_geometry"] != base:
            return Layout("unavailable", reason="invalid-layout")
        overrides = {item["point"]: item for item in overlay["points"]}
        known = {p["id"] for p in path["points"]}
        if overrides.keys() - known:
            return Layout("unavailable", reason="invalid-layout")
        for point in path["points"]:
            if point["id"] in overrides:
                point["device"] = dict(x=point["x"], y=point["y"])
                point.update(x=overrides[point["id"]]["x"], y=overrides[point["id"]]["y"], placed="owner")
        by_id = {p["id"]: p for p in path["points"]}
        order = geometry["strip_order"]
        distances = [0]
        for a, b in zip(order, order[1:] + order[:1]):
            pa, pb = by_id[a], by_id[b]
            distances.append(distances[-1] + math.hypot((pa["x"] - pb["x"]) * path["aspect"], pa["y"] - pb["y"]))
        if not distances[-1]:
            raise AdapterError("unsupported")
        for i, point in enumerate(order):
            by_id[point]["position"] = round(distances[i] / distances[-1], 4) % 1
        path["points"].sort(key=lambda p: (p["position"], int(p["id"].split(":")[1])))
        return replace(device, geometry=geometry, path=path, revision=revision(dict(geometry=geometry, path=path)))

    def stage(self, api, value, candidate, at):
        light = api.registry.get(value["light"])
        if light.adapter.config.adapter != "hue":
            raise AdapterError("unsupported")
        if ("points" in value) == ("reset" in value) or "reset" in value and value["reset"] is not True:
            raise AdapterError("bad-request")
        base = value["base_revision"]
        if not isinstance(base, str) or not re.fullmatch(r"[0-9a-f]{64}", base):
            raise AdapterError("bad-request")
        current = self.read(api, value["light"], at)
        if current.path is None or current.status not in ("ready", "stale"):
            raise AdapterError("unsupported")
        if base != current.revision:
            raise AdapterError("stale")
        points = value.get("points", [])
        if not isinstance(points, list) or len(points) > 256:
            raise AdapterError("bad-request")
        known, seen = {p["id"] for p in current.path["points"]}, set()
        for p in points:
            if (not isinstance(p, dict) or p.keys() != {"point", "x", "y"}
                    or not isinstance(p["point"], str) or p["point"] not in known or p["point"] in seen
                    or not number(p["x"], 0, 1) or not number(p["y"], 0, 1)):
                raise AdapterError("bad-request")
            seen.add(p["point"])
        overlay = dict(base_geometry=revision(dict(geometry=current.geometry)), points=deepcopy(points))
        device = light.adapter.read_layout(at=at)
        # If HA is selected, the inactive direct cache is still available to the
        # real overlay worker. This reference refuses absent direct geometry.
        effective = self.compose(device, overlay)
        encode_response(effective.envelope(value["light"]))
        if points:
            candidate["layout_overlays"][value["light"]] = overlay
        else:
            candidate["layout_overlays"].pop(value["light"], None)


class FakeHouse:
    """Deterministic house intents. Does not replace the owned house module."""
    def __init__(self):
        self.run = None
        self.sequence = 0

    def status(self, api, at):
        result = api.empty_house()
        if self.run:
            result.update(deepcopy(self.run))
            result["running"] = any(m["state"] == "running" for m in result["members"])
        return result

    def detach(self, light, reason):
        if self.run:
            for m in self.run["members"]:
                if m["light"] == light and m["state"] == "running":
                    m.update(state="detached", reason=reason)

    def fail(self, light, reason):
        self._member(light, "failed", reason)

    def repair(self, api, scene):
        if self.run and self.run["program"] == scene:
            self.run = None

    def _reason(self, exc):
        if exc.word == "layout-size-limit":
            return "size-limit"
        if exc.word in ("deadline-exceeded", "mqtt-disconnected"):
            return "device-unreachable"
        return exc.word if exc.word in HOUSE_REASONS else "unsupported"

    def action(self, api, path, value, at, *, deadline):
        start = path.endswith("start")
        view = api.library.view()
        targets, excluded = {}, []
        if start:
            api.scene(value["program"], visible=True)
            targets = view["scene_targets"][value["program"]]
            excluded = value.get("exclude", [])
            if (not isinstance(excluded, list) or any(not isinstance(i, str) for i in excluded)
                    or len(set(excluded)) != len(excluded) or any(i not in api.playbacks and i not in targets for i in excluded)):
                raise AdapterError("bad-request")
        elif value["look"] not in ("default", "warm", "off"):
            raise AdapterError("bad-request")
        owned = {m["light"] for m in self.run["members"] if m["state"] == "running"} if self.run else set()
        results, accepted = [], []
        for light in api.registry:
            lid = light.config.adapter.light
            prefs = view["light_states"].get(lid, {})
            reason = None
            if light.config.adapter.listed_only:
                reason = "listed-only"
            elif start:
                if not prefs.get("house_enabled", light.config.adapter.house_enabled):
                    reason = "opt-out"
                elif lid in excluded:
                    reason = "excluded"
                elif lid not in targets:
                    reason = "no-target"
            elif lid not in owned:
                reason = "not-member"
            if reason:
                results.append(dict(light=lid, outcome="skipped", reason=reason))
                continue
            try:
                api.preflight(lid, scene=value["program"] if start else None, stop=not start, at=at)
            except AdapterError as exc:
                results.append(dict(light=lid, outcome="refused", reason=self._reason(exc)))
                if not start:
                    api.clear(lid, at)
                    self._member(lid, "failed", self._reason(exc))
                continue
            accepted.append(lid)
            results.append(dict(light=lid, outcome="accepted", reason=None))
        if start:
            for orphan in sorted(targets.keys() - api.playbacks.keys()):
                results.append(dict(light=orphan, outcome="skipped" if orphan in excluded else "refused",
                                    reason="excluded" if orphan in excluded else "unsupported"))
            if accepted:
                api._check_deadline(deadline)
                phase = api.phase(accepted[0], at)
                started = []
                for lid in list(accepted):
                    recipe = api.recipe(lid, value["program"])
                    defaults = api.scene(value["program"]) if recipe.get("source") == "effect" else recipe
                    settings = deepcopy(api.playbacks[lid]["settings"])
                    settings.update(brightness=defaults["bri"], **{k: defaults[k] for k in ("transition", "plays", "direction")})
                    if defaults["tempo"] is not None:
                        settings["round"] = defaults["tempo"]
                    try:
                        api.begin(lid, at, scene=value["program"], effect=recipe.get("effect"), mapped=True, phase=phase, settings=settings)
                    except AdapterError as exc:
                        next(r for r in results if r["light"] == lid).update(outcome="refused", reason=self._reason(exc))
                    else:
                        started.append(lid)
                accepted = started
                if accepted:
                    self.sequence += 1
                    self.run = dict(run=format(self.sequence, "032x"), program=value["program"], started_at=at.wall,
                        run_library_revision=view["library_revision"], members=[dict(light=lid, state="running", reason=None) for lid in accepted])
        else:
            api._check_deadline(deadline)
            look = "default" if value["look"] == "warm" else value["look"]
            for lid in accepted:
                api.clear(lid, at, "user", look)
                prefs = api._playback(lid, at)
                colour = prefs["favourites"][int(prefs["chosen"]) - 1]["colour"]
                api.registry.get(lid).adapter.set_power(look == "default", colour=colour if look == "default" else None)
                self._member(lid, "ended", "user")
        status = 200 if accepted or all(r["outcome"] == "skipped" for r in results) else 409
        return status, dict(contract_version=3, status=self.status(api, at), results=results)

    def _member(self, light, state, reason):
        if self.run:
            for member in self.run["members"]:
                if member["light"] == light and member["state"] == "running":
                    member.update(state=state, reason=reason)

    def participation(self, api, light, enabled, at, *, commit, deadline):
        member = next((m for m in self.run["members"] if m["light"] == light and m["state"] == "running"), None) if self.run else None
        active = self.run and any(m["state"] == "running" for m in self.run["members"])
        join = enabled and active and not member and light in api.library.view()["scene_targets"][self.run["program"]]
        if join:
            api.preflight(light, scene=self.run["program"], at=at)
        elif not enabled and member:
            api.preflight(light, stop=True, at=at)
        api._check_deadline(deadline)
        commit()
        if join:
            recipe = api.recipe(light, self.run["program"])
            defaults = api.scene(self.run["program"]) if recipe.get("source") == "effect" else recipe
            phase_light = next(m["light"] for m in self.run["members"] if m["state"] == "running")
            phase = api.phase(phase_light, at)
            api._freeze(light, at)
            api.playbacks[light]["settings"].update(brightness=defaults["bri"], **{
                key: defaults[key] for key in ("transition", "plays", "direction")})
            if defaults["tempo"] is not None:
                api.playbacks[light]["settings"]["round"] = defaults["tempo"]
            api.begin(light, at, scene=self.run["program"], effect=recipe.get("effect"), mapped=True, phase=phase)
            self.run["members"] = [m for m in self.run["members"] if m["light"] != light]
            self.run["members"].append(dict(light=light, state="running", reason=None))
            self.run["members"].sort(key=lambda m: (m["light"] != "pendant", m["light"]))
        elif not enabled and member:
            p = api._playback(light, at)
            look = p["settings"]["end"]
            colour = p["favourites"][int(p["chosen"]) - 1]["colour"]
            api.clear(light, at, "user", look)
            api.registry.get(light).adapter.set_power(look == "default", colour=colour if look == "default" else None)
            self.detach(light, "opt-out")


class Runtime:
    def __init__(self, *, allowed_hosts=("127.0.0.1", "localhost")):
        guards.guard_environment()
        self.temporary = tempfile.TemporaryDirectory(prefix="lightycon-v3-")
        os.chmod(self.temporary.name, 0o700)
        self.allowed_hosts = tuple(allowed_hosts)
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
            config = AdapterConfig(light, adapter, "home-assistant" if adapter == "lametric-sky" else "direct",
                                   listed_only=listed, house_enabled=True, credential_owner="reference-" + light)
            configs.append(LightConfig(config, "Reference " + light, {"pendant": "pendant", "hue": "hue-area", "wled": "wled"}.get(adapter, "effects"), refs, (light,)))
        def factory(config):
            adapter = FixtureAdapter(config, clock=self.clock, pairing=self.pairing,
                                     direct_authorized=config.adapter != "lametric-sky")
            for surface in ("health", "layout", "effect-list", "current"):
                adapter.refresh(surface)
            return adapter
        self.registry = LightRegistry(tuple(configs), factory)
        self.library = FakeLibrary(factory_catalogue(self.clock().wall), self.state_directory.name)
        self.library.clock = self.clock
        identifiers = count(1)
        self.api = APIv3(self.registry, self.library, clock=self.clock, house=FakeHouse(), layouts=FakeLayouts(),
                         allowed_hosts=self.allowed_hosts, id_factory=lambda: "mine-" + format(next(identifiers), "016x"))
        for light in self.registry:
            lid = light.config.adapter.light
            light.adapter.route_owned = lambda lid=lid: self.api.playbacks[lid]["running"]
        self.faults = {}
        self.next_health, self.next_static = 10, 300

    def close(self):
        self.state_directory.cleanup()
        self.temporary.cleanup()

    def capture(self):
        for light in self.registry:
            light.adapter.events.prune()
        events = [dict(light=e.light, operation=e.operation, at=e.at, points=list(e.points)) for light in self.registry for e in light.adapter.events]
        # Stable controller order resolves simultaneous observations.
        return public_times(dict(events=sorted(events, key=lambda e: e["at"])))

    def _observe_tick(self, static=False):
        for light in self.registry:
            adapter = light.adapter
            for surface in (("layout", "effect-list") if static else ("health", "current")):
                adapter.refresh(surface)

    def advance(self, seconds):
        end = self.clock().mono + seconds
        while min(self.next_health, self.next_static) <= end:
            target = min(self.next_health, self.next_static)
            self.clock.advance(target - self.clock().mono)
            if self.next_static == target:
                self._observe_tick(True)
                self.next_static += 300
            if self.next_health == target:
                self._observe_tick()
                self.next_health += 10
            self.timers()
        self.clock.advance(end - self.clock().mono)
        self.timers()

    def timers(self):
        for lid, p in self.api.playbacks.items():
            if p["running"] and p["ends_at"] is not None and self.clock().wall >= p["ends_at"]:
                look = p["settings"]["end"]
                self.api.clear(lid, self.clock(), "timer", look)
                self.api.house._member(lid, "ended", "timer")
                try:
                    self.api.preflight(lid, stop=True)
                    prefs = self.api._playback(lid, self.clock())
                    self.registry.get(lid).adapter.set_power(look == "default", colour=prefs["favourites"][int(prefs["chosen"]) - 1]["colour"] if look == "default" else None)
                except AdapterError:
                    pass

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
                adapter.refresh(surface)
            return
        if value.keys() != {"action", "light", "kind"} or value["action"] != "fault" or value["kind"] not in FAULTS:
            raise AdapterError("bad-request")
        adapter = self.registry.get(value["light"]).adapter
        fault = value["kind"]
        if fault.startswith("disk-"):
            self.library.fault = fault  # global, independent of transport faults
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
        self.faults[value["light"]] = adapter.faults
        faults = adapter.faults
        adapter.fault(offline=bool(faults & {"offline", "throttle", "timeout-before-write"}),
            unauthorized="unauthorized" in faults, external_sync=bool(faults & {"external-sync", "claim-race"}),
            guard_known="sync-unknown" not in faults, ambiguous="timeout-after-write" in faults)
        for surface in ("health", "layout", "effect-list", "current"):
            if "timeout-after-write" in faults and surface == "current":
                continue  # initial quarantine; next successful state tick reconciles
            adapter.refresh(surface)
        truth = adapter.truth()
        if value["light"] == "pendant" and faults & {"offline", "throttle", "timeout-before-write"}:
            self.api.playbacks["pendant"]["lamps"] = dict(up="offline", down="offline")
        if (not adapter.config.listed_only and self.api.playbacks[value["light"]]["running"]
                and truth.state != "ready"):
            self.api.clear(value["light"], self.clock(), "foreign")
            self.api.house._member(value["light"], "failed", self.api.house._reason(AdapterError(truth.connection["blocked"] or "device-unreachable")))

    def colour_fixture(self, light):
        """One fixed typed command/receipt for reader QA, not an animation engine."""
        adapter = self.registry.require_control(light).adapter
        self.api.preflight(light, scene="rainbow")
        self.api.begin(light, self.clock(), scene="rainbow")
        if adapter.route == "home-assistant":
            points = ["entity:0", "entity:1"] if light == "pendant" else ["entity:0"]
        else:
            points = [p["id"] for p in adapter.read_layout().path["points"]]
        # Fixed normalized test samples; no alternate curve evaluator.
        samples = tuple(Sample(point, {"ct": 370}) for point in points)
        result = adapter.apply_colours(ColourFrame(0, self.api.play_settings(light), samples, adapter.read_layout().revision))
        p = self.api.playbacks[light]
        if light == "pendant":
            settings = asdict(self.api.play_settings(light))
            p["now"]["sent"] = dict(up={"ct": 370}, down={"ct": 370}, **settings)
            p["lamps"] = dict(up="online", down="online")
        else:
            p["now"]["sent"] = result["sent"]
        p["now"]["interval"] = 1
        self.api.house.detach(light, "user")

    def handle(self, request):
        path = request.get("path")
        if path not in ("/__fake/control", "/__fake/capture"):
            if request.get("method") == "POST" and path in ("/api/start", "/api/stop", "/api/effects/play", "/api/pairing/start"):
                try:
                    light = parse_body(request.get("body", b"{}"), empty=True).get("light", "pendant")
                    if "deadline-exceeded" in self.faults.get(light, set()) and not self.registry.get(light).config.adapter.listed_only:
                        request = dict(request, received_at=self.clock().mono - 3)
                except AdapterError:
                    pass
            return self.api.handle(request)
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
            with self.api.lock:
                self.control(value)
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
            request["received_at"] = runtime.clock().mono
            code, value = runtime.handle(request)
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
