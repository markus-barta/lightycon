"""V3 adapter boundary. Pure models/projections only: no network, disk or clock I/O.

The controller owns scheduling, operation lanes, generations and durable library
transactions. Adapters own validated observations and guarded transport dispatch.
See docs/adapter-interface.md before implementing a production adapter.
"""

from abc import abstractmethod
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
import hashlib
import json
import math
import re
import threading
from decimal import Decimal, ROUND_HALF_EVEN
from typing import Callable, Literal, Mapping, Protocol, TypeAlias, runtime_checkable

from ..library import check_private_json_depth

JSON: TypeAlias = None | bool | int | float | str | list["JSON"] | dict[str, "JSON"]

_DEFERRED = threading.local()


@contextmanager
def deferred_close(sink):
    """A13: collect transport closes requested on this thread into `sink`.

    The controller holds its state lock while it settles ends for a conditional
    Start; it runs the collected closes after releasing that lock. A None sink
    leaves closes inline, as everywhere else.
    """
    previous = getattr(_DEFERRED, "sink", None)
    _DEFERRED.sink = sink
    try:
        yield
    finally:
        _DEFERRED.sink = previous


def defer_close(close):
    """Queue `close` for the active deferred_close sink; False if none is active."""
    sink = getattr(_DEFERRED, "sink", None)
    if sink is None:
        return False
    sink.append(close)
    return True

AdapterName = Literal["pendant", "hue", "nanoleaf", "lametric-sky", "wled"]
Mode = Literal["direct", "home-assistant"]
Refresh = Literal["health", "layout", "effect-list", "current"]
DataStatus = Literal["ready", "stale", "unavailable", "unsupported"]
ErrorWord = Literal[
    "bad-request", "size-limit", "internal", "stale", "persistence-failed",
    "listed-only", "unsupported", "ha-unbound", "layout-size-limit", "syncing",
    "sync-unknown", "cache-stale", "not-paired", "needs-secret",
    "device-unreachable", "ambiguous-command", "mqtt-disconnected", "deadline-exceeded",
]
ERROR_STATUS = {
    "bad-request": 400, "size-limit": 400, "internal": 500, "stale": 409,
    "persistence-failed": 500, "listed-only": 400, "unsupported": 400,
    "ha-unbound": 400, "layout-size-limit": 400, "syncing": 409,
    "sync-unknown": 503, "cache-stale": 503, "not-paired": 503,
    "needs-secret": 503, "device-unreachable": 503, "ambiguous-command": 503,
    "mqtt-disconnected": 503, "deadline-exceeded": 503,
}
LAYOUT_VALID_SECONDS = EFFECT_LIST_VALID_SECONDS = 900
CURRENT_VALID_SECONDS = HEALTH_VALID_SECONDS = PAIRING_SECONDS = 30
LAYOUT_REFRESH_SECONDS = EFFECT_LIST_REFRESH_SECONDS = 300
CURRENT_REFRESH_SECONDS = HEALTH_REFRESH_SECONDS = 10
GUARD_VALID_SECONDS, GUARD_REFRESH_SECONDS = 2, 1
REQUEST_SECONDS, GUARD_READ_SECONDS = 3, 2
MAX_RESPONSE_BYTES, MAX_RAW_BYTES = 131072, 1048576
MAX_LAYOUT_POINTS, MAX_FRAME_SAMPLES = 1150, 1800


class AdapterError(Exception):
    """Fixed safe words only. Never attach a raw transport exception/payload."""

    def __init__(self, word: ErrorWord):
        if word not in ERROR_STATUS:
            raise ValueError("unknown adapter error")
        self.word, self.status = word, ERROR_STATUS[word]
        super().__init__(word)

    def body(self) -> dict:
        return {"error": self.word}


class PrivateStateError(AdapterError):
    """Unreadable per-output content; never use for custody or configuration."""

    def __init__(self):
        super().__init__("unsupported")


@dataclass(frozen=True)
class Moment:
    wall: float
    mono: float


class Clock(Protocol):
    def __call__(self) -> Moment: ...


@runtime_checkable
class HAClient(Protocol):
    """One private binding; identical to the HA worker's client boundary.

    Transport/authority/context fences belong to the client. Acknowledgements
    never synthesize device state. Never log raw replies or private identifiers.
    """
    binding: object
    authorized: bool
    @property
    @abstractmethod
    def stream_healthy(self) -> bool: ...
    @abstractmethod
    def validate_call(self, method, path, body): ...
    @abstractmethod
    def request(self, method: str, path: str, body: dict | None = None, *,
                deadline=None, is_current=lambda: True) -> "JSON | DispatchResult": ...
    @abstractmethod
    def states(self, *, deadline, is_current=lambda: True): ...
    @abstractmethod
    def subscribe(self, *, deadline=None): ...
    @abstractmethod
    def poll_events(self, *, timeout=1): ...
    @abstractmethod
    def is_echo(self, entity, state): ...
    @abstractmethod
    def reconciliation(self, epoch, *, deadline, is_current): ...
    @abstractmethod
    def close(self): ...


@dataclass(frozen=True)
class DispatchContext:
    """Absolute monotonic deadline plus generation/route/ownership fence.

    For HTTP, deadline is receipt.mono + REQUEST_SECONDS, never call-time + 3.
    Reuse it through queue/permit/lock waits, dispatch and response completion.
    Background work supplies its own bounded absolute deadline. is_current is
    pure and bounded; check before each write and before snapshot publication.
    """
    deadline: float
    is_current: Callable[[], bool] = field(repr=False)

    @classmethod
    def from_receipt(cls, received: Moment, is_current: Callable[[], bool]):
        return cls(received.mono + REQUEST_SECONDS, is_current)


DispatchOutcome = Literal[
    "not-sent", "accepted", "definitely-rejected", "known-partial", "uncertain",
]
ADAPTER_ERRORS = frozenset(ERROR_STATUS) - {"stale", "persistence-failed"}


@dataclass(frozen=True)
class DispatchResult:
    """Internal result, NEVER a wire envelope or proof of physical delivery.

    cancelled means owned playback generation and all unsent work were fenced;
    sent accounting remains. components records every attempted batch component
    in order, without payloads. A refused local call is not-sent, even when it
    reports an existing quarantine epoch. accepted also covers local commits;
    a late fenced acceptance has error=deadline-exceeded and no published frame.
    uncertain requires cancellation and a quarantine epoch; its error is
    ambiguous-command, syncing or sync-unknown under ordered truth precedence.
    """
    outcome: DispatchOutcome
    cancelled: bool = False
    quarantine_epoch: int | None = None
    error: ErrorWord | None = None
    components: tuple[DispatchOutcome, ...] = ()
    frame: dict | None = None
    pairing: "PairingReply | None" = None

    def __post_init__(self):
        outcomes = ("not-sent", "accepted", "definitely-rejected", "known-partial", "uncertain")
        if (self.outcome not in outcomes or any(c not in outcomes for c in self.components)
                or type(self.cancelled) is not bool or not isinstance(self.components, tuple)
                or self.quarantine_epoch is not None and (
                    type(self.quarantine_epoch) is not int or self.quarantine_epoch < 1)
                or self.error is not None and self.error not in ADAPTER_ERRORS
                or self.outcome != "accepted" and self.error is None
                or self.outcome == "accepted" and self.error not in (None, "deadline-exceeded", "internal")
                or self.outcome == "uncertain" and (
                    self.error not in ("ambiguous-command", "syncing", "sync-unknown")
                    or not self.cancelled or self.quarantine_epoch is None)
                or "uncertain" in self.components and self.outcome != "uncertain"
                or self.outcome == "not-sent" and any(c != "not-sent" for c in self.components)
                or self.outcome == "definitely-rejected" and any(
                    c not in ("not-sent", "definitely-rejected") for c in self.components)
                or self.outcome == "accepted" and any(c != "accepted" for c in self.components)
                or self.outcome == "known-partial" and not (
                    "known-partial" in self.components or "accepted" in self.components
                    and any(c in ("not-sent", "definitely-rejected") for c in self.components))
                or self.frame is not None and (self.outcome != "accepted" or self.error is not None)
                or self.pairing is not None and (self.outcome != "accepted" or self.error is not None)):
            raise ValueError("invalid dispatch result")


@dataclass(frozen=True)
class QuarantineState:
    """Private physical-output scope; binding is opaque and must not be logged."""
    epoch: int
    route: Mode
    outputs: tuple[str, ...]
    dispatches: tuple[int, ...]
    binding: object = field(repr=False)


@dataclass(frozen=True)
class ReconciliationSnapshot:
    """Strict observation proof or an adapter-reported A7 relaxation clearance.

    Controllers consume the result of reconcile() and its atomic snapshot():
    a cleared matching epoch plus cleared_by_relaxation identifies the A7 path.
    That path lacks an ordering proof, so qualifies() is false by design; do
    not use it to veto the adapter's clearance or recreate quarantine. A9 can
    introduce a newer epoch, which an older clearance must never override.
    """
    epoch: int
    observed: Moment
    through: int  # ordered through this dispatch ordinal
    state: dict  # detached, bounded normalized actual control/ownership state
    ordered: bool
    control_complete: bool
    ownership_complete: bool
    device_derived: bool  # an HA self-echo alone is False
    cleared_by_relaxation: bool = False  # A7/R2 clearance; false for strict proof

    def qualifies(self, quarantine: QuarantineState) -> bool:
        """Strict proof predicate; A7 relaxation does not establish ordering."""
        return bool(quarantine.dispatches and type(self.epoch) is int and self.epoch == quarantine.epoch
                    and type(self.through) is int and self.through >= max(quarantine.dispatches)
                    and all(flag is True for flag in (self.ordered, self.control_complete,
                                                      self.ownership_complete, self.device_derived)))


@dataclass(frozen=True)
class AdapterSnapshot:
    observation: "RouteObservation"
    generation: int
    quarantine: QuarantineState | None
    reconciliation: ReconciliationSnapshot | None
    dispatches: tuple["DispatchRecord", ...] = ()


@dataclass(frozen=True)
class DispatchRecord:
    """Bounded post-return accounting; a late reply never publishes a frame."""
    ordinal: int
    epoch: int
    outcome: DispatchOutcome
    draining: bool = False
    late_reply: bool = False
    cleared_by_relaxation: bool = False  # A7/R2 accounting; never a sent receipt


def fresh(observed: float | None, now: float, window: float) -> bool:
    """Validity includes the exact right boundary; wall jumps never renew it."""
    return observed is not None and 0 <= now - observed <= window


def public_time(value):
    """Project one nullable Time using its decimal value and nearest-even."""
    if value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise AdapterError("internal")
    return float(Decimal(str(value)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_EVEN))


def public_interval(value):
    """Project one published interval (contract v3 PositiveSeconds).

    At most four fractional digits, nearest-even on the shortest decimal like
    Time, and within 0 < s <= 3600. Scheduling keeps the unrounded value.
    """
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise AdapterError("internal")
    rounded = Decimal(str(value)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_EVEN)
    return float(min(Decimal(3600), max(Decimal("0.0001"), rounded)))


def public_times(value):
    """One public Time projection, shared by wire encoding and frame hashing.

    Never round animation clocks, phases or colour samples. Hashes must see the
    same published timestamps as the reader, including adapter-sourced times.
    """
    times = {"server_time", "checked_at", "observed_at", "started_at", "ends_at", "at"}
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if key in times:
                item = public_time(item)
            result[key] = public_times(item)
        return result
    if isinstance(value, (list, tuple)):
        return [public_times(item) for item in value]
    return value


def canonical_bytes(value: JSON) -> bytes:
    """Hash published data only. Geometry rounding belongs to its validator."""
    def normalize(item):
        if isinstance(item, float):
            if not math.isfinite(item):
                raise AdapterError("bad-request")
            return int(item) if item.is_integer() else item
        if isinstance(item, dict):
            return {key: normalize(val) for key, val in item.items()}
        if isinstance(item, (list, tuple)):
            return [normalize(val) for val in item]
        return item
    return json.dumps(normalize(public_times(value)), sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def revision(value: JSON) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def require_fits(value: JSON) -> None:
    if len(canonical_bytes(value)) > MAX_RESPONSE_BYTES:
        raise AdapterError("size-limit")


@dataclass(frozen=True)
class AdapterConfig:
    light: str
    adapter: AdapterName
    mode: Mode = "direct"
    listed_only: bool = False
    house_enabled: bool = False
    fallback: bool = False
    # Private, nonsecret configured identity; never a public projection/path.
    credential_owner: str = field(default="reference", repr=False)

    def physical_identity(self):
        """Stable configured identity/route, excluding all policy/display flags."""
        return dict(light=self.light, adapter=self.adapter, mode=self.mode,
                    credential_owner=self.credential_owner)

    def __post_init__(self):
        if (self.adapter not in ("pendant", "hue", "nanoleaf", "lametric-sky", "wled")
                or self.mode not in ("direct", "home-assistant")
                or not isinstance(self.light, str) or not re.fullmatch(r"[a-z0-9-]{1,24}", self.light)
                or any(type(flag) is not bool for flag in (self.listed_only, self.house_enabled, self.fallback))
                or not isinstance(self.credential_owner, str) or not self.credential_owner):
            raise AdapterError("bad-request")


@dataclass(frozen=True)
class RouteObservation:
    """Authorization survives outages; revoke it on definitive unauthorized.

    selected is an already arbitrated route, not permission to choose fallback.
    A controller must never change it after an ambiguous dispatch.
    """
    selected: Mode | None = None
    direct_paired: bool = False
    ha_authorized: bool = False
    ha_bound: bool = False
    ha_usable: bool = False
    direct_health: float | None = None  # monotonic successful observations
    ha_health: float | None = None
    checked_at: float | None = None  # public wall time of latest attempt
    external_sync: bool = False
    guard_known: bool = True  # production Hue must establish its guard explicitly
    ambiguous: bool = False
    supported: bool = True
    closing: bool = False


@dataclass(frozen=True)
class ConnectionTruth:
    state: str
    paired: bool
    reachable: bool
    connection: dict


def connection_truth(config: AdapterConfig, obs: RouteObservation, now: Moment) -> ConnectionTruth:
    """Contract §2 ordered truth table; no I/O or implicit fallback selection."""
    route = obs.selected or config.mode
    direct_paired = config.adapter == "wled" or obs.direct_paired
    paired = direct_paired if route == "direct" else obs.ha_authorized and obs.ha_bound
    health = obs.direct_health if route == "direct" else obs.ha_health
    reachable = fresh(health, now.mono, HEALTH_VALID_SECONDS)
    ha_available = (obs.ha_bound and obs.ha_authorized and obs.ha_usable
                    and fresh(obs.ha_health, now.mono, HEALTH_VALID_SECONDS))
    active = obs.selected
    if config.listed_only:
        state, blocked, active = "listed-only", "listed-only", None
    elif obs.external_sync:
        state, blocked = "syncing", "syncing"
    elif not obs.guard_known:
        state, blocked = "offline", "sync-unknown"
    elif obs.ambiguous:
        state, blocked = "offline", "ambiguous-command"
    elif route == "home-assistant" and not obs.ha_bound:
        state, blocked, active, paired, reachable = "unsupported", "ha-unbound", None, False, False
    elif not paired:
        owner_secret = route == "home-assistant" or config.adapter == "lametric-sky"
        state = "needs-secret" if owner_secret else "unpaired"
        blocked, active = ("needs-secret" if owner_secret else "not-paired"), None
    elif not obs.supported:
        state, blocked, active = "unsupported", "unsupported", None
    elif (reachable and not obs.closing and active is not None
          and (route == "direct" or ha_available)):
        state, blocked = "ready", None
    else:
        state, blocked, reachable = "offline", "device-unreachable", False
    fallback = active == "home-assistant" and config.mode == "direct"
    connection = dict(active=active, fallback=fallback,
                      reason=("direct-unavailable" if fallback else "configured") if active else None,
                      checked_at=obs.checked_at, direct_paired=direct_paired,
                      ha_bound=obs.ha_bound, ha_available=ha_available, blocked=blocked)
    return ConnectionTruth(state, bool(paired), reachable, connection)


@dataclass(frozen=True)
class Support:
    """Validated function gates, never inferred from an adapter name alone."""
    on_off: bool = True
    colour: bool = True
    effects: bool = False
    spatial: bool = False
    brightness: bool = True


@dataclass(frozen=True)
class Capabilities:
    on_off: bool
    colour: bool
    effects: bool
    spatial: bool
    pairing: Literal["link-button", "power-button", "owner-secret", "none"]
    transport: str | None
    brightness: bool = False

    def public(self) -> dict:
        return {key: getattr(self, key) for key in
                ("on_off", "colour", "effects", "spatial", "brightness", "pairing", "transport")}


def capabilities(config: AdapterConfig, truth: ConnectionTruth, support: Support,
                 layout_ready: bool, effects_valid: bool) -> Capabilities:
    route = truth.connection["active"] or config.mode
    pairing = {"hue": "link-button", "nanoleaf": "power-button",
               "lametric-sky": "owner-secret"}.get(config.adapter, "none")
    transport = {"pendant": "mqtt", "hue": "hue-entertainment-v2",
                 "nanoleaf": "nanoleaf-http", "lametric-sky": "lmsp", "wled": "wled-json"}[config.adapter]
    if route == "home-assistant":
        pairing, transport = "none", "ha-rest"
    result = Capabilities(support.on_off, support.colour,
                          support.effects and effects_valid
                          and (route == "home-assistant" or config.adapter not in ("pendant", "hue")),
                          support.spatial and layout_ready and route == "direct"
                          and config.adapter != "pendant", pairing,
                          transport if truth.connection["active"] else None)
    result = replace(result, brightness=bool(support.brightness and support.on_off
        and truth.paired and truth.connection["active"] is not None
        and truth.state not in ("listed-only", "unsupported", "unpaired")))
    if config.listed_only:
        result = Capabilities(False, False, False, False, "none", None)
    return result


@dataclass(frozen=True)
class Layout:
    status: DataStatus
    observed_at: float | None = None
    revision: str | None = None
    reason: str | None = None
    geometry: dict | None = None
    path: dict | None = None

    def summary(self) -> dict:
        return {key: getattr(self, key) for key in ("status", "observed_at", "revision", "reason")}

    def envelope(self, light: str) -> dict:
        return dict(contract_version=3, light=light, layout=asdict(self))


@dataclass(frozen=True)
class LayoutCache:
    geometry: dict
    path: dict
    observed: Moment
    failed: bool = False

    def read(self, now: Moment) -> Layout:
        stale = self.failed or not fresh(self.observed.mono, now.mono, LAYOUT_VALID_SECONDS)
        return Layout("stale" if stale else "ready", self.observed.wall,
                      revision(dict(geometry=self.geometry, path=self.path)),
                      "device-unreachable" if self.failed else None, self.geometry, self.path)


@dataclass(frozen=True)
class EffectRef:
    id: str
    name: str

    def __post_init__(self):
        valid_id = (isinstance(self.id, str) and
                    (re.fullmatch(r"(?:nanoleaf|sky|ha):[0-9a-f]{64}", self.id)
                     or re.fullmatch(r"wled:(?:0|[1-9][0-9]{0,4})", self.id)
                     and int(self.id[5:]) <= 65535))
        if not valid_id or not valid_text(self.name, byte_limit=96):
            raise AdapterError("size-limit")


def valid_text(value, *, scalar_limit=None, byte_limit=None):
    if (not isinstance(value, str) or not value or value.isspace()
            or any(ord(c) < 32 or 127 <= ord(c) <= 159 or 0xD800 <= ord(c) <= 0xDFFF
                   or ord(c) in (0x061C, 0x200E, 0x200F, 0x2028, 0x2029)
                   or 0x202A <= ord(c) <= 0x202E or 0x2066 <= ord(c) <= 0x2069 for c in value)):
        return False
    return ((scalar_limit is None or len(value) <= scalar_limit)
            and (byte_limit is None or len(value.encode("utf-8")) <= byte_limit))


@dataclass(frozen=True)
class EffectCurrent:
    scope: str
    effect: EffectRef | None


@dataclass(frozen=True)
class Effects:
    status: DataStatus
    items: tuple[EffectRef, ...] = ()
    current: tuple[EffectCurrent, ...] = ()
    observed_at: float | None = None
    revision: str | None = None
    reason: str | None = None

    def summary(self) -> dict:
        return dict(status=self.status, observed_at=self.observed_at,
                    revision=self.revision, count=len(self.items), reason=self.reason)

    def envelope(self, light: str) -> dict:
        return dict(contract_version=3, light=light,
                    effects=dict(self.summary_without_count(),
                                 items=[asdict(item) for item in self.items],
                                 current=[asdict(item) for item in self.current]))

    def summary_without_count(self) -> dict:
        return {key: value for key, value in self.summary().items() if key != "count"}


@dataclass(frozen=True)
class EffectsCache:
    items: tuple[EffectRef, ...]
    current: tuple[EffectCurrent, ...]
    listed: Moment
    observed: Moment  # current observation; refreshing this NEVER renews listed
    failed: bool = False
    unknown_current: bool = False

    def list_valid(self, now: Moment) -> bool:
        return fresh(self.listed.mono, now.mono, EFFECT_LIST_VALID_SECONDS)

    def read(self, now: Moment) -> Effects:
        stale = (self.failed or not self.list_valid(now)
                 or not fresh(self.observed.mono, now.mono, CURRENT_VALID_SECONDS))
        current = () if self.unknown_current else self.current
        payload = dict(items=[asdict(item) for item in self.items],
                       current=[asdict(item) for item in current])
        reason = "device-unreachable" if self.failed else "unknown-current" if self.unknown_current else None
        if stale and not self.failed:
            reason = None
        return Effects("stale" if stale else "ready", self.items, current,
                       self.observed.wall, revision(payload), reason)


@dataclass(frozen=True)
class Sample:
    point: str
    colour: dict  # already evaluated by the single shared v2 curve and normalized


@dataclass(frozen=True)
class PlaySettings:
    program: str = "rainbow"
    brightness: int = 80
    round: int = 48
    offset: int = 0
    transition: int = 100
    plays: Literal["loop", "pingpong"] = "loop"
    direction: Literal["forward", "reverse"] = "forward"


@dataclass(frozen=True)
class ColourFrame:
    phase: float  # internal unreversed phase, not rounded status phase
    settings: PlaySettings
    samples: tuple[Sample, ...]
    layout_revision: str | None = None  # required for direct spatial output


@dataclass(frozen=True)
class PairingReply:
    status: Literal[200, 202]
    paired: bool

    def body(self) -> dict:
        return dict(contract_version=3, paired=self.paired)


class CredentialStore(Protocol):
    """Private storage callback; no credential is returned by any adapter method.

    Atomically validate/save only if is_current() and monotonic time < deadline.
    Enforce private state-directory custody and the §8 fsync/no-follow rules.
    Return True only after durability, without logging any input/exception.
    """
    def __call__(self, owner: str, material: bytes, *, deadline: float,
                 is_current: Callable[[], bool]) -> bool: ...


@runtime_checkable
class Adapter(Protocol):
    """Interface v2. Pure snapshots may run under a caller snapshot lock.

    refresh/reconcile/output/pairing may perform bounded I/O: callers MUST drop
    snapshot locks first. Transport permits are separate. Expected mutation
    refusals RETURN DispatchResult(error=word); never throw away classification
    in AdapterError. No raw transport exceptions escape. Invalid pure reads may
    raise AdapterError(bad-request/unsupported/size-limit), as documented below.
    No mutator has a success-shaped default implementation.
    """
    config: AdapterConfig

    @abstractmethod
    def connection_refusal(self, *, mode: Mode, fallback: bool) -> ErrorWord | None:
        """Pure pre-commit decision, serialized with configure_connection.

        Publication must not introduce a refusal after this decision passed.
        """
        ...
    @property
    @abstractmethod
    def verified_direct(self) -> bool: ...
    @abstractmethod
    def observe(self) -> RouteObservation: ...
    @abstractmethod
    def snapshot(self) -> AdapterSnapshot:
        """Atomic detached observation, generation, epoch and reconciliation.

        No I/O. Consume adapter-owned clearance here after reconcile(), including
        A7 cleared_by_relaxation; its strict qualifies() predicate stays false.
        Never override a newer quarantine with an older reconciliation record.
        """
        ...
    @abstractmethod
    def configure_connection(self, *, mode: Mode, fallback: bool) -> DispatchResult:
        """Local committed preferences only; never clear quarantine or do I/O.

        Preserve route caches on no-op/fallback-only saves. Caller drains owned
        playback before changing selected route. Check listed-only first.
        """
        ...
    @abstractmethod
    def clear_frame(self) -> DispatchResult:
        """Local receipt invalidation only; no look, I/O or quarantine clearance."""
        ...
    @abstractmethod
    def publish_frame(self, frame: dict, *, context: DispatchContext | None = None) -> DispatchResult:
        """Local complete accepted frame remap; validate shape/hash and fence.

        Must refer to the current accepted receipt, never manufacture one from
        reconciliation/partial output. Only its scene program may be remapped.
        """
        ...
    @abstractmethod
    def effect_list_valid(self, *, at: Moment) -> bool:
        """Pure separate list freshness, independent of current-state freshness."""
        ...
    @abstractmethod
    def cancel(self) -> DispatchResult:
        """Immediately fence owned unsent output; preserve sent accounting/epoch.

        Local and I/O-free. Physical stream release needs separate guarded I/O.
        Listed-only refuses before changing anything.
        """
        ...
    @abstractmethod
    def reconcile(self, *, epoch: int, context: DispatchContext | None = None) -> DispatchResult:
        """Scheduler-only, even offline/stopped. Atomically clear matching epoch
        on the first strict command-matrix proof or reviewed A7/R2 relaxation
        observation, with A9 backoff after suspected late writes. The adapter
        owns that decision; consume its result and snapshot(), rather than
        requiring qualifies() for a cleared_by_relaxation record. Retain actual
        observed state, leave playback stopped and publish no sent receipt.
        Old callbacks cannot clear new epochs. Failed reads create no uncertainty.
        """
        ...
    @abstractmethod
    def refresh(self, surface: Refresh, *, context: DispatchContext | None = None) -> DispatchResult:
        """Scheduler-only bounded refresh; GET projections never refresh.

        Local admission refusal is not-sent and does not age/fail caches.
        Successful unrelated reads never clear quarantine. Passive refresh is
        permitted on listed-only fixtures; it cannot start output/pairing work.
        """
        ...
    @abstractmethod
    def truth(self, *, at: Moment | None = None) -> ConnectionTruth: ...
    @abstractmethod
    def capabilities(self, *, at: Moment | None = None) -> Capabilities: ...
    @abstractmethod
    def read_layout(self, *, at: Moment | None = None) -> Layout: ...
    @abstractmethod
    def read_effects(self, *, at: Moment | None = None) -> Effects: ...
    @abstractmethod
    def read_frame(self) -> dict:
        """Pure detached frame envelope; pendant raises unsupported."""
        ...
    @abstractmethod
    def apply_colours(self, frame: ColourFrame, *, context: DispatchContext | None = None) -> DispatchResult:
        """Guarded same-generation complete batch; response/handoff, not readback."""
        ...
    @abstractmethod
    def play_effect(self, effect: str, settings: PlaySettings, *,
                    context: DispatchContext | None = None) -> DispatchResult: ...
    @abstractmethod
    def set_power(self, on: bool, *, colour: Mapping | None = None,
                  brightness: int = 200, transition: float = 2, stop: bool = False,
                  context: DispatchContext | None = None) -> DispatchResult:
        """stop=True cancels locally before look refusal, except listed-only.

        Quarantine refuses ambiguous-command unless a reviewed adapter-specific
        ordered off/release procedure applies. Its acknowledgement cannot clear
        the epoch. Defaults and on-looks have no quarantine bypass.
        """
        ...
    @abstractmethod
    def pairing_start(self, *, context: DispatchContext | None = None) -> DispatchResult:
        """Accepted result.pairing is PairingReply; job retains first-202 deadline."""
        ...
    @abstractmethod
    def pairing_status(self) -> bool: ...
