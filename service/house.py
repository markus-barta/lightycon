"""V3 house handlers and target-library plans; importing performs no I/O.

Integration contract:
* The HTTP owner enforces origin/header/operation lanes before these handlers.
* read_library returns a detached COMMITTED LibraryView, even while pending.
  Build StatusV3 lights with light_status, which uses that committed participation
  and effective layout, rather than the registry's bootstrap configuration.
* TargetEdit/ParticipationEdit are staged inside the OPS-866 serialized writer:
  reserve complete wrappers, rebase/revalidate, file-fsync/replace/directory-fsync,
  then publish under the SAME controller lock. Never publish a refused plan.
* After the durable write, under the final publish lock, prepare_participation
  reconciles the CURRENT run before the committed view is swapped. Its guarded
  preparation never rejects an already saved write: it records a safe failure.
  Then publish_participation applies the prepared data without callbacks/I/O;
  its result always says committed, with repair_required on inconsistencies.
* Inject read_layout(light, at=Moment) for the EFFECTIVE layout, including the
  committed overlay. The engine pins Intent.layout_revision (effective), uses
  that path for sampling and rechecks it before dispatch. Adapter device-cache
  revisions are a separate transport fence, never the evaluator's layout pin.
* The engine consumes Intent objects, using its one evaluator and rate queues.
  It must call dispatch_ready immediately before dispatch and check generation
  again on completion. No house method sends a device command or refreshes data.
  Every layout/recipe/mapping/settings repaint of an owned member MUST use replan
  instead of a bare generation bump. Apply settings/phase continuity with the
  shared evaluator first, under this lock; replan preserves the captured timer.
* Inject the controller lock, live Playback objects, monotonic clock and pure
  read_guard(light, at=Moment). It only snapshots a verified ordered background
  GuardObservation for Hue areas on either route, including reviewed HA guards;
  other light types do not need or read one. It MUST NOT do I/O or wait for rate
  permits. Refresh required guards at <=1s outside the controller lock; house
  refuses required observations older than 2s. The transport still performs its
  authoritative serialized dispatch recheck outside snapshot locks. Request reads
  share the original <=2s total budget; background
  dispatch/replan work gets one new <=2s budget, shared by every retry.
* A superseding member repaint advances generation through replan. Before any
  other engine invalidation report failed(intent, "ambiguous-command"), ended(),
  or detach(), as appropriate, under the same lock. Quarantine/cancellation stay
  atomic with that report; no old house callback may cancel independent work.

This module does not activate v3 HTTP, implement a second engine or write storage.
"""

from copy import deepcopy
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
import json
import math
import re
from threading import RLock
from typing import Callable
from uuid import uuid4

from .adapters.base import AdapterError, Moment, canonical_bytes, public_time as _public_time, require_fits

MAX_REVISION = 9007199254740991
SAFETY = frozenset(("device-unreachable", "syncing", "sync-unknown", "cache-stale",
                    "not-paired", "needs-secret", "unsupported", "ambiguous-command",
                    "ha-unbound", "size-limit"))
BACKGROUND_BUDGET = 2.0


@dataclass(frozen=True)
class GuardObservation:
    """Immutable, verified guard snapshot, published in order by its owner.

    `at` is the successful observation time, never the time this is read.
    A missing event cannot renew it. Route/binding changes invalidate the owner's
    snapshot; `route` also fences a snapshot from the previous selected route.
    """
    at: Moment
    route: str
    reason: str | None = None
    ordered: bool = True


class DispatchDecision(Enum):
    READY = "ready"
    REPLAN_QUEUED = "replan-queued"
    NOT_MEMBER = "not-member"
    DEFERRED = "deferred"
    SKIPPED = "skipped"

    def __bool__(self):
        # Existing boolean gates remain safe: only READY permits dispatch.
        return self is DispatchDecision.READY


def identifier(value):
    return isinstance(value, str) and re.fullmatch(r"[a-z0-9-]{1,24}", value) is not None


def integer(value, low, high):
    return type(value) is int and low <= value <= high


def number(value, low, high):
    return (type(value) in (int, float) and low <= value <= high and math.isfinite(value)
            and Decimal(str(value)) == Decimal(str(value)).quantize(Decimal("0.0001")))


def public_time(value):
    if value is None:
        return None
    rounded = _public_time(value)
    if not number(rounded, 0, 253402300799.9999):
        raise AdapterError("internal")
    return rounded


def request(body, required, optional=(), *, limit=1024):
    """Closed action validation, optionally decoding the original UTF-8 bytes.

    Dict callers MUST already have enforced raw byte count and JSON lexical
    constraints at the HTTP boundary; reserialization cannot detect whitespace,
    exponent spelling or duplicate keys that a previous parser discarded.
    """
    if isinstance(body, bytes):
        if len(body) > limit:
            raise AdapterError("size-limit")
        def pairs(items):
            result = {}
            for key, value in items:
                if key in result:
                    raise AdapterError("bad-request")
                result[key] = value
            return result
        def decimal(text):
            if "e" in text.lower() or len(text.partition(".")[2]) > 4:
                raise AdapterError("bad-request")
            return float(text)
        def reject(_):
            raise AdapterError("bad-request")
        try:
            body = json.loads(body.decode("utf-8"), object_pairs_hook=pairs,
                              parse_float=decimal, parse_constant=reject)
        except (ValueError, UnicodeError, RecursionError):
            raise AdapterError("bad-request") from None
    try:
        encoded = canonical_bytes(body)
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise AdapterError("bad-request") from None
    if len(encoded) > limit:
        raise AdapterError("size-limit")
    required = set(required) | {"contract_version"}
    if (not isinstance(body, dict) or not required <= body.keys()
            or body.keys() - required - set(optional)
            or type(body["contract_version"]) is not int or body["contract_version"] != 3
            or "expect" in body and not integer(body["expect"], 0, MAX_REVISION)):
        raise AdapterError("bad-request")
    return deepcopy(body)


def check_expect(body, revision):
    if "expect" in body and body["expect"] != revision:
        raise AdapterError("stale")


def validate_recipe(value):
    keys = {"kind", "colours", "tempo", "bri", "transition", "plays", "direction"}
    if not isinstance(value, dict) or value.keys() != keys:
        raise AdapterError("bad-request")
    moving = value["kind"] == "moving"
    colours = value["colours"]
    if (value["kind"] not in ("moving", "still") or not isinstance(colours, list)
            or not (2 <= len(colours) <= 8 if moving else len(colours) == 2)
            or not integer(value["bri"], 1, 100)
            or not integer(value["transition"], 0, 100)
            or value["plays"] not in ("loop", "pingpong")
            or value["direction"] not in ("forward", "reverse")
            or (not integer(value["tempo"], 2, 3600) if moving else
                value["tempo"] is not None or value["transition"] != 0
                or value["plays"] != "loop" or value["direction"] != "forward")):
        raise AdapterError("bad-request")
    positions = []
    for colour in colours:
        if not isinstance(colour, dict):
            raise AdapterError("bad-request")
        keys = colour.keys() - ({"position"} if moving else set())
        if keys == {"ct"}:
            valid = integer(colour["ct"], 153, 500)
        else:
            valid = (keys == {"hue", "sat"} and number(colour["hue"], 0, 720)
                     and number(colour["sat"], 0, 100))
        if not valid or moving and ("position" not in colour or not number(colour["position"], 0, 1)):
            raise AdapterError("bad-request")
        if moving:
            positions.append(colour["position"])
    if moving and (any(a >= b for a, b in zip(positions, positions[1:]))
                   or value["plays"] == "loop" and positions[-1] - positions[0] >= 1):
        raise AdapterError("bad-request")
    return deepcopy(value)


def validate_target(target):
    if not isinstance(target, dict):
        raise AdapterError("bad-request")
    if target == {"source": "self"}:
        return deepcopy(target)
    if target.get("source") == "colours":
        validate_recipe({key: value for key, value in target.items() if key != "source"})
    elif target.keys() == {"source", "effect"} and target["source"] == "effect":
        effect = target["effect"]
        if not isinstance(effect, str) or not (
                re.fullmatch(r"(?:nanoleaf|sky|ha):[0-9a-f]{64}", effect)
                or re.fullmatch(r"wled:(?:0|[1-9][0-9]{0,4})", effect)
                and int(effect[5:]) <= 65535):
            raise AdapterError("bad-request")
    else:
        raise AdapterError("bad-request")
    return deepcopy(target)


@dataclass(frozen=True)
class LibraryView:
    revision: int
    pending: bool
    # Root recipes only, with the seven recipe keys; includes hidden roots.
    roots: dict
    visible: frozenset
    targets: dict
    participation: dict


def targets_payload(library, scene):
    if not identifier(scene) or scene not in library.roots:
        raise AdapterError("bad-request")
    result = dict(contract_version=3, library_revision=library.revision,
                  library_pending=library.pending, id=scene,
                  targets=deepcopy(library.targets[scene]))
    require_fits(result)
    return result


@dataclass(frozen=True)
class TargetEdit:
    base_revision: int
    scene: str
    targets: dict
    removed: tuple


def stage_targets(body, library, configured, *, patch=False):
    body = request(body, ("id", "light", "target") if patch else ("id", "targets"),
                   ("expect",), limit=1024 if patch else 16384)
    check_expect(body, library.revision)
    scene = body["id"]
    if not identifier(scene) or scene not in library.roots or library.revision == MAX_REVISION:
        raise AdapterError("bad-request")
    previous = library.targets[scene]
    candidate = deepcopy(previous) if patch else body["targets"]
    if patch:
        light, target = body["light"], body["target"]
        if not identifier(light) or light not in configured and light not in previous:
            raise AdapterError("bad-request")
        if target is None:
            candidate.pop(light, None)
        else:
            candidate[light] = target
    if (not isinstance(candidate, dict) or not 1 <= len(candidate) <= 16
            or candidate.get("pendant") != {"source": "self"}):
        raise AdapterError("bad-request")
    for light, target in candidate.items():
        if not identifier(light) or light not in configured and previous.get(light) != target:
            raise AdapterError("bad-request")
        validate_target(target)
    # Reserve both complete representations, including maximum revision/expect.
    envelope = dict(contract_version=3, id=scene, targets=candidate)
    if len(canonical_bytes(dict(envelope, expect=MAX_REVISION))) > 16384:
        raise AdapterError("size-limit")
    require_fits(dict(envelope, library_revision=MAX_REVISION, library_pending=False))
    return TargetEdit(library.revision, scene, deepcopy(candidate),
                      tuple(sorted(previous.keys() - candidate.keys())))


@dataclass
class Playback:
    """Controller-owned runtime only. Never serialize this into the library."""
    settings: dict
    phase: float = 0
    phase_at: float = 0
    running: bool = False
    started_at: float | None = None
    ends_at: float | None = None
    generation: int = 0
    chosen_colour: dict = field(default_factory=lambda: {"ct": 370})
    sent: dict | None = None
    last_end: dict | None = None

    def phase_now(self, at):
        return (self.phase + (at.mono - self.phase_at) / self.settings["round"]) % 1 if self.running else self.phase


@dataclass(frozen=True)
class Intent:
    light: str
    generation: int
    run: str | None
    operation: str
    route: str
    at: Moment
    phase: float
    settings: dict
    target: dict | None = None
    look: str | None = None
    colour: dict | None = None
    layout_revision: str | None = None
    # Look intents use native 1..254 units and seconds, independently of scene
    # settings. Engine normalizes the captured favourite through the shared
    # colour profile before set_power(look == "default", colour=..., ...).
    power_brightness: int = 200
    power_transition: int = 2


@dataclass(frozen=True)
class HouseReply:
    status: int
    body: dict


@dataclass(frozen=True)
class ParticipationEdit:
    base_revision: int
    light: str
    enabled: bool
    run: str | None
    generation: int
    target: dict | None
    look: str | None
    colour: dict | None


@dataclass(frozen=True)
class ParticipationPublication:
    edit: ParticipationEdit
    run: str | None
    generation: int | None
    at: Moment | None
    target: dict | None = None
    look: str | None = None
    colour: dict | None = None
    route: str | None = None
    layout_revision: str | None = None
    failure: str | None = None
    repair_required: bool = False


@dataclass(frozen=True)
class PublicationResult:
    committed: bool = True
    repair_required: bool = False


class House:
    def __init__(self, registry, playbacks, read_library: Callable[[], LibraryView], *,
                 clock, read_guard=None, lock=None, run_id=None, read_layout=None, read_truth=None):
        self.registry, self.playbacks, self.read_library = registry, playbacks, read_library
        self.clock, self.read_guard = clock, read_guard
        if read_layout is None and any(entry.config.adapter.adapter == "hue" for entry in registry):
            raise AdapterError("bad-request")  # an overlay-aware reader is mandatory for Hue
        self.read_layout = read_layout or (lambda light, *, at: registry.get(light).adapter.read_layout(at=at))
        self.read_truth = read_truth or (lambda light, *, at: registry.get(light).adapter.truth(at=at))
        self.lock, self.run_id = lock or RLock(), run_id or (lambda: uuid4().hex)
        self.ids = tuple(light.config.adapter.light for light in registry)
        if set(self.ids) != set(playbacks):
            raise AdapterError("bad-request")
        self.run = self.program = self.started_at = self.run_revision = None
        self.members, self.intents = {}, []

    def _deadline(self, deadline):
        if self.clock().mono >= deadline:
            raise AdapterError("deadline-exceeded")

    def _background_deadline(self, deadline):
        cap = self.clock().mono + BACKGROUND_BUDGET
        return cap if deadline is None else min(deadline, cap)

    def _check_guard(self, light, route, at):
        """Bounded snapshot work only; read_guard never reads the transport."""
        # Contract §§2/7/9: the required sync guard belongs to Hue areas,
        # including HA fallback or a reviewed HA binary-sensor binding. Other
        # adapters keep their own truth/ownership checks and polling floors.
        if self.registry.get(light).config.adapter.adapter != "hue":
            return
        if self.read_guard is None:
            raise AdapterError("sync-unknown")
        try:
            observation = self.read_guard(light, at=at)
        except AdapterError:
            raise
        except Exception:
            raise AdapterError("internal") from None
        try:
            if (not isinstance(observation, GuardObservation) or observation.ordered is not True
                    or not isinstance(observation.at, Moment) or observation.route != route
                    or type(observation.at.mono) not in (int, float)
                    or not 0 <= at.mono - observation.at.mono <= 2):
                raise AdapterError("sync-unknown")
        except (TypeError, OverflowError):
            raise AdapterError("sync-unknown") from None
        if observation.reason is not None:
            if not isinstance(observation.reason, str) or observation.reason not in SAFETY:
                raise AdapterError("sync-unknown")
            raise AdapterError(observation.reason)

    def _owned(self, light):
        member = self.members.get(light)
        playback = self.playbacks[light]
        return (member is not None and member[0] == "running" and playback.running
                and member[2] == playback.generation)

    def status(self):
        with self.lock:
            library = self.read_library()
            result = dict(contract_version=3, library_revision=library.revision,
                          library_pending=library.pending,
                          running=any(self._owned(light) for light in self.members),
                          run=self.run, program=self.program, started_at=public_time(self.started_at),
                          run_library_revision=self.run_revision,
                          members=[self._member_status(light)
                                   for light in self.ids if light in self.members])
            require_fits(result)
            return result

    def light_status(self, playbacks, *, at):
        """StatusV3 Light entries from the same COMMITTED controller snapshot.

        Use this instead of the configuration-only registry projection once a
        library is attached. Pending flags never supply candidate participation.
        """
        with self.lock:
            library = self.read_library()
            entries = self.registry.status_entries(playbacks, at=at)
            for entry in entries:
                config = self.registry.get(entry["id"]).config.adapter
                entry["house_enabled"] = bool(library.participation.get(entry["id"], False)) and not config.listed_only
                entry["layout"] = self.read_layout(entry["id"], at=at).summary()
                entry["capabilities"]["spatial"] &= entry["layout"]["status"] == "ready"
            return entries

    def _member_status(self, light):
        state, reason, _ = self.members[light]
        if state == "running" and not self._owned(light):
            playback = self.playbacks[light]
            end = playback.last_end
            if not playback.running and end and end["reason"] in ("user", "timer", "foreign"):
                state, reason = "ended", end["reason"]
            else:
                state, reason = "detached", "user"
        return dict(light=light, state=state, reason=reason)

    def _preflight(self, light, target, look, at, deadline):
        self._deadline(deadline)
        entry = self.registry.require_control(light)
        adapter = entry.adapter
        if look is None and callable(getattr(adapter, "check_start", None)):
            adapter.check_start()
        # As in APIv3.preflight: off is judged by the adapter's present time.
        judged = None if look == "off" else at
        truth = self.read_truth(light, at=judged)
        if truth.state != "ready":
            raise AdapterError(truth.connection["blocked"] or "device-unreachable")
        caps = adapter.capabilities(at=judged)
        layout_revision = None
        if look is not None:
            if not caps.on_off or look == "default" and not caps.colour:
                raise AdapterError("unsupported")
        elif target["source"] == "effect":
            effects = adapter.read_effects(at=at)
            if effects.reason == "size-limit":
                raise AdapterError("size-limit")
            # Adapter capabilities.effects certifies a successful list observation
            # <=900s old. Detail may be stale solely because CURRENT is >30s old;
            # that must not prevent selection from the independently fresh list.
            if not caps.effects:
                raise AdapterError("cache-stale" if effects.status != "unsupported" else "unsupported")
            if target["effect"] not in {item.id for item in effects.items}:
                raise AdapterError("unsupported")
        else:
            if not caps.colour:
                raise AdapterError("unsupported")
            route = truth.connection["active"]
            if route == "direct" and entry.config.kind != "pendant":
                layout = self.read_layout(light, at=at)
                if layout.reason == "size-limit":
                    raise AdapterError("size-limit")
                if layout.reason in ("orientation-unconfirmed", "invalid-layout"):
                    # These require configuration/overlay repair, not a cache
                    # refresh. A2 explicitly requires unsupported for rotation.
                    raise AdapterError("unsupported")
                if layout.status != "ready":
                    raise AdapterError("unsupported" if layout.status == "unsupported" else "cache-stale")
                if not caps.spatial:
                    raise AdapterError("unsupported")
                layout_revision = layout.revision
        self._check_guard(light, truth.connection["active"], at)
        self._deadline(deadline)
        return truth.connection["active"], layout_revision

    @staticmethod
    def _reason(error):
        if error.word == "deadline-exceeded":
            raise error
        if error.word in ("internal", "bad-request", "stale"):
            raise error
        if error.word == "persistence-failed":
            raise AdapterError("internal") from None
        return {"layout-size-limit": "size-limit", "mqtt-disconnected": "device-unreachable"}.get(
            error.word, error.word if error.word in SAFETY else "unsupported")

    def _effective(self, library, scene, light):
        target = library.targets[scene].get(light)
        if target is None:
            return None
        return dict(source="colours", **deepcopy(library.roots[scene])) if target["source"] == "self" else deepcopy(target)

    def _start_member(self, light, target, phase, at, route, library, layout_revision=None):
        playback = self.playbacks[light]
        recipe = library.roots[self.program] if target["source"] == "effect" else target
        settings = playback.settings
        settings.update(program=self.program, brightness=recipe["bri"], transition=recipe["transition"],
                        plays=recipe["plays"], direction=recipe["direction"])
        if recipe["tempo"] is not None:
            settings["round"] = recipe["tempo"]
        playback.phase, playback.phase_at = phase, at.mono
        playback.running, playback.started_at = True, at.wall
        playback.ends_at = at.wall + settings["duration"] * 60 if settings["duration"] else None
        playback.generation += 1
        playback.sent = None
        self.members[light] = ("running", None, playback.generation)
        self.intents.append(Intent(light, playback.generation, self.run, "start", route, at, phase,
                                   deepcopy(settings), deepcopy(target), layout_revision=layout_revision))

    def _cancel(self, light, at, state, reason, *, look=None, colour=None, route=None):
        playback = self.playbacks[light]
        playback.phase, playback.phase_at = playback.phase_now(at), at.mono
        playback.running, playback.started_at, playback.ends_at = False, None, None
        playback.generation += 1
        playback.sent = None
        playback.last_end = dict(at=at.wall, reason=reason if reason in ("timer", "foreign") else "user",
                                 look=look or "none")
        self.members[light] = (state, reason, playback.generation)
        if look is not None:
            self.intents.append(Intent(light, playback.generation, self.run, "look", route, at,
                                       playback.phase, deepcopy(playback.settings), look=look,
                                       colour=deepcopy(colour)))

    def _reply(self, results):
        code = 409 if any(r["outcome"] == "refused" for r in results) and not any(
            r["outcome"] == "accepted" for r in results) else 200
        body = dict(contract_version=3, status=self.status(), results=results)
        require_fits(body)
        return HouseReply(code, body)

    def start(self, body, *, deadline):
        body = request(body, ("program",), ("exclude", "expect"))
        for _ in range(16):  # bound contention even with a nonadvancing test clock
            with self.lock:
                self._deadline(deadline)
                library = deepcopy(self.read_library())
                check_expect(body, library.revision)
                scene, exclude = body["program"], body.get("exclude", [])
                if (not identifier(scene) or scene not in library.visible or not isinstance(exclude, list)
                        or any(not identifier(light) for light in exclude) or len(exclude) != len(set(exclude))
                        or set(exclude) - set(self.ids) - library.targets[scene].keys()):
                    raise AdapterError("bad-request")
                stamp = (self.run, tuple((light, self.playbacks[light].generation) for light in self.ids))
            at, results, accepted = self.clock(), [], {}
            for light in self.ids:
                config = self.registry.get(light).config.adapter
                target = self._effective(library, scene, light)
                reason = ("listed-only" if config.listed_only else "opt-out" if not library.participation.get(light, False)
                          else "excluded" if light in exclude else "no-target" if target is None else None)
                if reason is not None:
                    results.append(dict(light=light, outcome="skipped", reason=reason))
                    continue
                try:
                    route = self._preflight(light, target, None, at, deadline)
                    accepted[light] = (target, route)
                    results.append(dict(light=light, outcome="accepted", reason=None))
                except AdapterError as error:
                    results.append(dict(light=light, outcome="refused", reason=self._reason(error)))
            for light in sorted(library.targets[scene].keys() - set(self.ids)):
                results.append(dict(light=light, outcome="skipped" if light in exclude else "refused",
                                    reason="excluded" if light in exclude else "unsupported"))
            with self.lock:
                self._deadline(deadline)
                current = self.read_library()
                check_expect(body, current.revision)
                if (current.revision != library.revision or current.participation != library.participation
                        or stamp != (self.run, tuple((light, self.playbacks[light].generation) for light in self.ids))):
                    continue
                # Final route/guard check at serialized acceptance; refusals remain
                # per-light and cannot turn the entire action into a fixed C error.
                at = self.clock()
                for light, (target, route) in tuple(accepted.items()):
                    try:
                        accepted[light] = (target, self._preflight(light, target, None, at, deadline))
                    except AdapterError as error:
                        accepted.pop(light)
                        results[self.ids.index(light)] = dict(light=light, outcome="refused", reason=self._reason(error))
                current = self.read_library()
                check_expect(body, current.revision)
                if (current.revision != library.revision or current.participation != library.participation
                        or stamp != (self.run, tuple((light, self.playbacks[light].generation) for light in self.ids))):
                    continue
                # Snapshot passes may cross a freshness boundary. Start timers
                # at acceptance and recheck ages without refreshing anything.
                at = self.clock()
                for light, (target, route) in tuple(accepted.items()):
                    try:
                        if self._preflight(light, target, None, at, deadline) != route:
                            raise AdapterError("device-unreachable")
                    except AdapterError as error:
                        accepted.pop(light)
                        results[self.ids.index(light)] = dict(light=light, outcome="refused", reason=self._reason(error))
                self._deadline(deadline)
                if accepted:
                    run = self.run_id()
                    if not isinstance(run, str) or not re.fullmatch(r"[0-9a-f]{32}", run):
                        raise AdapterError("internal")
                    phase = self.playbacks[next(iter(accepted))].phase_now(at)
                    # Previously owned, unaccepted lights continue independently;
                    # dropping house ownership does not cancel their generation.
                    self.run, self.program, self.started_at, self.run_revision = run, scene, at.wall, library.revision
                    self.members = {}
                    for light, (target, validation) in accepted.items():
                        route, layout_revision = validation
                        self._start_member(light, target, phase, at, route, library, layout_revision)
                return self._reply(results)
        raise AdapterError("deadline-exceeded")

    def stop(self, body, *, deadline):
        body = request(body, ("look",))
        look = "default" if body["look"] == "warm" else body["look"]
        if look not in ("default", "off"):
            raise AdapterError("bad-request")
        with self.lock:
            self._deadline(deadline)
            at, results = self.clock(), []
            library = self.read_library()
            for light in self.ids:
                if self.registry.get(light).config.adapter.listed_only:
                    results.append(dict(light=light, outcome="skipped", reason="listed-only"))
                elif not self._owned(light):
                    results.append(dict(light=light, outcome="skipped", reason="not-member"))
                else:
                    try:
                        # Reconcile a committed opt-out defensively, even if a
                        # host missed its publication hook. Every owned member
                        # stops; its own then-look wins over the house look.
                        participating = library.participation.get(light, False)
                        member_look = look if participating else self.playbacks[light].settings["end"]
                        route, _ = self._preflight(light, None, member_look, at, deadline)
                    except AdapterError as error:
                        reason = self._reason(error)
                        self._cancel(light, at, "failed", reason)
                        results.append(dict(light=light, outcome="refused", reason=reason))
                    else:
                        self._cancel(light, at, "ended" if participating else "detached",
                                     "user" if participating else "opt-out", look=member_look,
                                     colour=self.playbacks[light].chosen_colour if member_look == "default" else None,
                                     route=route)
                        results.append(dict(light=light, outcome="accepted", reason=None))
            return self._reply(results)

    def stage_participation(self, body, *, deadline):
        body = request(body, ("light", "enabled"), ("expect",))
        with self.lock:
            light = body["light"]
            if not identifier(light):
                raise AdapterError("bad-request")
            self.registry.require_control(light)
            library = self.read_library()
            check_expect(body, library.revision)
            if type(body["enabled"]) is not bool or library.revision == MAX_REVISION:
                raise AdapterError("bad-request")
            target = look = colour = None
            active = any(self._owned(member) for member in self.members)
            if body["enabled"] and active and not self._owned(light):
                target = self._effective(library, self.program, light)
                if target is not None:
                    self._preflight(light, target, None, self.clock(), deadline)
            elif not body["enabled"] and self._owned(light):
                look = self.playbacks[light].settings["end"]
                colour = deepcopy(self.playbacks[light].chosen_colour) if look == "default" else None
                self._preflight(light, None, look, self.clock(), deadline)
            return ParticipationEdit(library.revision, light, body["enabled"], self.run,
                                     self.playbacks[light].generation, target, look, colour)

    def participation_current(self, edit):
        """Writer rebase hook, under controller lock, BEFORE durability."""
        return (self.read_library().revision == edit.base_revision and self.run == edit.run
                and self.playbacks[edit.light].generation == edit.generation)

    def prepare_participation(self, edit, *, deadline):
        """Reconcile at the final publish lock, including play during disk I/O.

        Caller holds this lock continuously through committed-view swap and
        publish_participation. Initial staging still refuses unsafe joins/leaves
        BEFORE I/O. Here durability has succeeded: failures become safe runtime
        results, never a failed HTTP write. No device commands are dispatched.
        """
        with self.lock:
            at = generation = None
            target = look = colour = route = layout_revision = failure = None
            repair = False
            try:
                generation = self.playbacks[edit.light].generation
                at = self.clock()
                library = self.read_library()
                if not edit.enabled and self._owned(edit.light):
                    same = self.run == edit.run and self.playbacks[edit.light].generation == edit.generation
                    # Initial staging captured this generation's accepted look.
                    # If disk I/O crossed a new run, stage its capture here before
                    # the guard; publication never rereads mutable settings.
                    look = edit.look if same and edit.look is not None else self.playbacks[edit.light].settings["end"]
                    colour = (deepcopy(edit.colour) if same and edit.look is not None else
                              deepcopy(self.playbacks[edit.light].chosen_colour)) if look == "default" else None
                    route, _ = self._preflight(edit.light, None, look, at, deadline)
                elif edit.enabled and not self._owned(edit.light) and any(
                        self._owned(member) for member in self.members):
                    target = self._effective(library, self.program, edit.light)
                    if target is not None:
                        route, layout_revision = self._preflight(edit.light, target, None, at, deadline)
                at = self.clock()
                if target is not None or look is not None:
                    if self._preflight(edit.light, target, look, at, deadline) != (route, layout_revision):
                        raise AdapterError("cache-stale")
                return ParticipationPublication(edit, self.run, generation, at,
                                                deepcopy(target), look, colour, route, layout_revision)
            except Exception as error:
                # Only allowlisted runtime reasons leave this boundary. In
                # particular deadline/internal cannot turn saved bytes into 500.
                failure = error.word if isinstance(error, AdapterError) else "unsupported"
                failure = {"layout-size-limit": "size-limit", "mqtt-disconnected": "device-unreachable"}.get(
                    failure, failure)
                repair = not isinstance(error, AdapterError) or failure not in SAFETY
                if repair:
                    failure = "cache-stale"
            return ParticipationPublication(edit, self.run, generation, at,
                                            target, look, colour, route, layout_revision, failure, repair)

    def publish_participation(self, prepared, *, library):
        """Pure, total post-commit apply; caller holds the shared publish lock.

        No clock, library reader, adapter, guard or host callback is invoked.
        Return committed/repair_required even for a stale/inconsistent prepared
        plan. The host responds 200 StatusV3 and schedules writer repair when
        flagged; it must never translate this saved write into 500 internal.
        """
        with self.lock:
            light, repair = None, True
            try:
                edit, light, at = prepared.edit, prepared.edit.light, prepared.at
                repair = prepared.repair_required
                if at is None:
                    raise ValueError("missing prepared time")  # local invariant; never a public exception
                mismatch = (library.revision <= edit.base_revision
                            or library.participation.get(light) != edit.enabled
                            or self.run != prepared.run
                            or self.playbacks[light].generation != prepared.generation)
                if mismatch:
                    if not library.participation.get(light, False) and self._owned(light):
                        self._cancel(light, at, "detached", "opt-out")
                    return PublicationResult(repair_required=True)
                if not edit.enabled and self._owned(light):
                    self._cancel(light, at, "detached", "opt-out",
                                 look=prepared.look if prepared.failure is None else None,
                                 colour=prepared.colour, route=prepared.route)
                elif prepared.target is not None and not self._owned(light) and any(
                        self._owned(member) for member in self.members):
                    if prepared.failure is not None:
                        self.members[light] = ("failed", prepared.failure, self.playbacks[light].generation)
                    else:
                        reference = next(member for member in self.ids if self._owned(member))
                        self._start_member(light, prepared.target, self.playbacks[reference].phase_now(at), at,
                                           prepared.route, library, prepared.layout_revision)
            except Exception:
                # A violated validated-input invariant is a committed repair,
                # with queued local work fenced, never an exception to writer.
                repair = True
                playback, member = self.playbacks.get(light), self.members.get(light)
                if playback is not None and member is not None and member[0] == "running" and member[2] == playback.generation:
                    playback.generation += 1
                    playback.running, playback.started_at, playback.ends_at, playback.sent = False, None, None, None
                    self.members[light] = ("failed", "cache-stale", playback.generation)
            return PublicationResult(repair_required=repair)

    def detach(self, light):
        """Single-light Start/effect/Stop calls this before accepting its intent."""
        with self.lock:
            if self._owned(light):
                self.members[light] = ("detached", "user", self.playbacks[light].generation)

    def target_removed(self, scene, light):
        """Post-durable mapping removal: cancel only still-owned work, no look."""
        with self.lock:
            if self.program == scene and self._owned(light):
                self._cancel(light, self.clock(), "detached", "user")

    def scene_unavailable(self, scene):
        """Post-durable hide/delete; selection/sent repair belongs to library."""
        with self.lock:
            if self.program == scene:
                for light in self.ids:
                    if self._owned(light):
                        self._cancel(light, self.clock(), "detached", "user")
                self.members = {}
                self.run = self.program = self.started_at = self.run_revision = None

    def ended(self, light, generation, reason):
        """Report an end BEFORE the engine advances this generation.

        House records the member's then-look and fences local frames. The engine
        owns scheduling that look with its shared end evaluator/guard; this hook
        never schedules a second look or overwrites a newer engine generation.
        """
        with self.lock:
            if reason not in ("user", "timer", "foreign"):
                raise AdapterError("bad-request")
            if self._owned(light) and self.playbacks[light].generation == generation:
                look = self.playbacks[light].settings["end"] if reason == "timer" else None
                self._cancel(light, self.clock(), "ended", reason)
                self.playbacks[light].last_end["look"] = look or "none"

    def failed(self, intent, reason):
        with self.lock:
            if reason not in SAFETY:
                raise AdapterError("bad-request")
            if self.playbacks[intent.light].generation == intent.generation:
                # A detached/independent generation must never be cancelled by
                # an old house callback, including replace-while-running.
                if self._owned(intent.light):
                    self._cancel(intent.light, self.clock(), "failed", reason)
                elif intent.operation == "look":
                    # A queued Stop/opt-out look already ended local playback.
                    # Fence the refused look too, so recovery cannot revive it.
                    playback = self.playbacks[intent.light]
                    playback.generation += 1
                    playback.sent = None
                    member = self.members.get(intent.light)
                    if intent.run == self.run and member is not None and member[2] == intent.generation:
                        state, cause = ("failed", reason) if member[0] == "ended" else member[:2]
                        self.members[intent.light] = (state, cause, playback.generation)

    @staticmethod
    def _runtime_reason(error):
        word = error.word if isinstance(error, AdapterError) else None
        return {"layout-size-limit": "size-limit", "mqtt-disconnected": "device-unreachable"}.get(
            word, word if word in SAFETY else "cache-stale")

    def replan(self, light, *, deadline=None):
        """Queue current-phase replacement work for a still-owned member.

        The engine applies accepted settings/tempo changes with its shared phase
        evaluator under this lock BEFORE calling, without advancing generation.
        This hook reads the committed target/effective layout, rechecks safety,
        fences old batches and retags ownership. Run identity, start/end times,
        chosen colour and last_end survive. It never adopts independent work.
        Omit deadline for a new background budget of <=2s; an explicit deadline
        can only shorten it. Retries share it. Expiry defers without cancelling
        playback or relabelling a healthy cache; the engine reschedules the work.
        """
        budget_error = None
        try:
            deadline = self._background_deadline(deadline)
        except Exception as error:
            budget_error = error
        with self.lock:
            if not self._owned(light):
                return False
            playback = self.playbacks[light]
            stamp = self.run, playback.generation
            at = None
            try:
                if budget_error is not None:
                    raise budget_error
                for _ in range(16):
                    if (self.run, playback.generation) != stamp or not self._owned(light):
                        return False
                    at = self.clock()
                    self._deadline(deadline)
                    library = deepcopy(self.read_library())
                    participating = library.participation.get(light, False)
                    target = self._effective(library, self.program, light) if self.program in library.visible else None
                    if not participating:
                        look = playback.settings["end"]
                        colour = deepcopy(playback.chosen_colour) if look == "default" else None
                        try:
                            route, _ = self._preflight(light, None, look, at, deadline)
                        except Exception as error:
                            if isinstance(error, AdapterError) and error.word == "deadline-exceeded":
                                raise
                            # The opt-out is already committed. Match the
                            # publication path: detach, with no unsafe look.
                            look = colour = route = None
                        # A snapshot accessor may expose a newer committed view.
                        if (self.run, playback.generation) != stamp or not self._owned(light):
                            return False
                        if self.read_library() != library:
                            continue
                        self._cancel(light, self.clock(), "detached", "opt-out", look=look,
                                     colour=colour, route=route)
                        return False
                    if target is None:
                        self._cancel(light, at, "detached", "user")
                        return False
                    route, layout_revision = self._preflight(light, target, None, at, deadline)
                    if (self.run, playback.generation) != stamp or not self._owned(light):
                        return False
                    at = self.clock()
                    if self._preflight(light, target, None, at, deadline) != (route, layout_revision):
                        continue  # still-ready layout/route changed during the guard
                    if (self.run, playback.generation) != stamp or not self._owned(light):
                        return False
                    current = self.read_library()
                    if (current.revision != library.revision or current.participation != library.participation
                            or current.targets != library.targets or current.roots != library.roots
                            or current.visible != library.visible):
                        continue
                    phase = playback.phase_now(at)
                    intent = Intent(light, playback.generation + 1, self.run, "replan", route, at, phase,
                                    deepcopy(playback.settings), target, layout_revision=layout_revision)
                    playback.phase, playback.phase_at = phase, at.mono
                    advance = getattr(playback, "replan_generation", None)
                    if callable(advance):
                        advance()
                    else:
                        playback.generation += 1
                    playback.sent = None
                    self.members[light] = ("running", None, playback.generation)
                    self.intents.append(intent)
                    return True
                raise AdapterError("deadline-exceeded")
            except Exception as error:
                if isinstance(error, AdapterError) and error.word == "deadline-exceeded":
                    return False
                if (self.run, playback.generation) == stamp and self._owned(light):
                    reason = self._runtime_reason(error)
                    if at is not None:
                        self._cancel(light, at, "failed", reason)
                    else:
                        playback.generation += 1
                        playback.running, playback.started_at, playback.ends_at, playback.sent = False, None, None, None
                        self.members[light] = ("failed", reason, playback.generation)
                return False

    def dispatch_ready(self, intent, *, deadline=None):
        """Only READY is truthy. No decision touches the device.

        REPLAN_QUEUED owns a replacement; NOT_MEMBER means the engine must repaint
        independent work itself. DEFERRED keeps ownership but needs rescheduling
        with a new background budget. Never reuse an expired HTTP deadline.
        """
        budget_error = None
        try:
            deadline = self._background_deadline(deadline)
        except Exception as error:
            budget_error = error
        with self.lock:
            playback = self.playbacks[intent.light]
            if playback.generation != intent.generation:
                return DispatchDecision.SKIPPED
            owned = self._owned(intent.light)
            try:
                if budget_error is not None:
                    raise budget_error
                route, layout_revision = self._preflight(intent.light, intent.target, intent.look, self.clock(), deadline)
                # Pin the complete passive result immediately before dispatch.
                route, layout_revision = self._preflight(intent.light, intent.target, intent.look,
                                                         self.clock(), deadline)
                if playback.generation != intent.generation or owned and not self._owned(intent.light):
                    return DispatchDecision.SKIPPED
                if route != intent.route:
                    raise AdapterError("device-unreachable")
                if layout_revision != intent.layout_revision:
                    if not self._owned(intent.light):
                        return DispatchDecision.NOT_MEMBER
                    if self.replan(intent.light, deadline=deadline):
                        return DispatchDecision.REPLAN_QUEUED
                    return (DispatchDecision.DEFERRED if self._owned(intent.light)
                            else DispatchDecision.SKIPPED)
            except Exception as error:
                if isinstance(error, AdapterError) and error.word == "deadline-exceeded":
                    return DispatchDecision.DEFERRED
                self.failed(intent, self._runtime_reason(error))
                return DispatchDecision.SKIPPED
            return DispatchDecision.READY

    def take_intents(self):
        with self.lock:
            intents, self.intents = self.intents, []
            return deepcopy(intents)
