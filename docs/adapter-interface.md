# V3 adapter interface

This skeleton implements the shared Python boundary for the binding
[v3 contract](contract-v3.md), inheriting the [v2 curve](contract-v2.md).
It neither enables v3 on the existing service nor establishes hardware support.
Shared models use only the standard library. Production transport dependencies
are loaded on explicit activation. Importing these modules performs no I/O.

## Ownership

| Worker | Owned implementation files | Additional required evidence |
| --- | --- | --- |
| Pendant | `service/adapters/pendant.py` | Two reviewed DeviceRef/topic bindings, MQTT v5/noLocal SUBACK authority, private file custody, whole-client retirement and the finite device-derived Z2M recovery profile below. |
| Hue | `service/adapters/hue.py` | CLIP local indices, explicit membership/backbone, filtered ownership events, authoritative guard, non-stealing busy/claim-race proof, reviewed DTLS codec. |
| Nanoleaf | `service/adapters/nanoleaf.py` | Authenticated rotated panel layout/control square and installed-firmware temporary static bulk fixture; no persistent effect writes. |
| Sky | `service/adapters/lametric_sky.py` (direct worker); `service/adapters/lametric_sky_ha.py` (optional HA) | Initial direct route under §11 A8: needs-secret until an owner key is validated, then verified pixel-canvas LMSP. Direct effects are not-supported. Approximate off requires a validated display endpoint and restores prior brightness on Start/default. HA needs an explicit reviewed binding/profile and connection write. Physical tiles require separate evidence. |
| WLED | `service/adapters/wled.py` | State/info/active-map fixtures, exact grouping/mirror/gap transforms, explicit segments, no preset/config/playlist/geometry/live-override writes. Actual commissioning LED counts remain unknown. |
| HA | `service/adapters/home_assistant.py` | Closed REST calls, exact reviewed entities, filtered WS plus local filtering, capability/effect intersections and guard semantics. |
| House/layout | `service/house.py`, `service/layout_overlay.py` | Run generations/partial results, join-now/uncheck-then, committed maps, fixed device bounds/overlay reset/conflicts. |

Workers implement `base.Adapter` against these shared files without editing
them concurrently. Request a coordinated interface amendment when necessary.
The engine and library workers own their separate modules. No adapter imports
or edits the current controller to implement an alternative curve.

## Models and calls

`AdapterConfig` is immutable reviewed configuration: LightId, adapter, configured
mode, listed-only policy, participation, fallback policy and a private nonsecret
credential-owner identity. It contains no endpoint, credential or enrollment
input. Production construction also injects private reviewed transport/binding,
clock, credential storage, controller generation/lease and shared rate buckets.
One instance represents one logical light. Areas sharing a bridge share its
credential job, rate budget and ownership guard, with disjoint explicit outputs.
The four projections `truth`, `capabilities`, `read_layout` and `read_effects`
accept optional keyword `at: Moment`. Registry status requires one captured
`at` for every light, capability and cache, also used for server_time/phase;
sampling the clock independently can disagree at a freshness boundary.

| Method | Contract |
| --- | --- |
| `observe()` | Latest immutable route observations. Successful monotonic observation times are distinct from public wall-clock `checked_at`, the latest attempt. Health never creates authorization; a definitive unauthorized result revokes it. |
| `configure_connection(mode=...,fallback=...)` | Publish only committed preferences through this public interface, with no transport I/O. Preserve caches valid for the selected route. Preference-only writes and no-ops retain the accepted route; the controller cancels owned playback without a look before a selected-route change. Inactive route caches may be reused while still valid. No private observation/cache writes by the API. |
| `effect_list_valid(at=...)` | Pure freshness check of the separately retained successful list observation, independently of current-state freshness. The API checks it before dispatch. |
| `clear_frame()` / `publish_frame(frame)` | Clear an obsolete generation's frame, or publish a complete controller-mapped frame with its scene ID and recomputed canonical hash. No transport I/O. |
| `refresh(surface)` | Scheduler-only bounded health/layout/effect-list/current refresh. Schedule asynchronously in production under shared budgets. A passive reader never initiates refresh. Completion callbacks must check route/generation/ownership. Only successful observations renew the corresponding cache. |
| `truth()` | Pure ordered §2 projection through `connection_truth`; no implicit route switch. Authorization is for the selected route, otherwise configured mode; `direct_paired` is independent. Configured WLED direct is authorized even offline. |
| `capabilities()` | Function ceilings reduced by verified firmware, ownership, route, cache bounds and listed-only policy through `Support`/`capabilities`. HA has no spatial output; offline support is distinct from dispatch eligibility. Production Hue spatial needs the claim proof. Sky starts on direct with owner-secret; verified canvas enables colour/spatial, validated display enables approximate off, and direct effects remain disabled under A8. |
| `read_layout()` | Detached `Layout`; `.envelope(light)` gives exactly `{contract_version:3,light,layout}`. Summary excludes geometry/path. Hash canonical published `{geometry,path}`, without timestamps. Geometry is already validated/rounded by the adapter/layout worker. |
| `read_effects()` | Detached `Effects`; `.envelope(light)` gives exactly `{contract_version:3,light,effects}`. Summary has status/time/revision/count/reason only. Hash canonical `{items,current}`. Keep separate list and current success times. |
| `apply_colours(frame)` | `ColourFrame` captures internal phase, `PlaySettings`, ordered complete normalized `Sample`s and direct spatial layout revision. Samples come from the single shared curve at that phase, with the published positions and vertical still weight. Adapter validates the complete bound/membership/revision before dispatch, rechecks guards and publishes only a complete same-generation batch in `DispatchResult.frame`. No partial frame becomes observable. |
| `play_effect(id,settings)` | ID only, exact private-selector lookup in a successfully observed list no older than 900 seconds. Unknown/stale current alone does not block a fresh-list selection. Select once; no persistent effect creation. Reference result is an independent effect (`program=null`); a controller's mapped-effect batch must retain its scene ID. |
| `set_power(on,colour=...,brightness=200,transition=2,brightness_percent=None)` | Captured end/default look. Legacy brightness uses 1..254 native units; A12 default looks supply saved brightness and, where supported, exact integer `brightness_percent` 1..100 to avoid double rounding. Chosen colour and supported two-second fade remain controller-captured. Sky scales default-look pixels exactly once, like scenes, without A12 display writes; existing A8 off/restore is unchanged. No layout/list dependency. Refuse an unsafe look even when stopping local playback. |
| `update_brightness(settings)` | Native-effect adapters only: guarded brightness write and complete new frame receipt, preserving the selected effect without reselecting it or cancelling the run. Uses the same context, ownership, validation, budget and uncertainty gates as other output. The controller preserves phase and timer. Scene brightness is captured by the next frame instead. |
| `read_frame()` | Exactly `{contract_version:3,light,frame}`; pendant refuses `400 unsupported`. Non-pendant frame holds `sent,samples`. Its hash is canonical `{sent without frame,samples}`. Reference calls return response-confirmed intended commands; production MQTT/stream handoff must say `handoff`, never physical receipt. |
| `pairing_start()` | Accepted `DispatchResult.pairing` holds `PairingReply`: immediate 200 true for already validated prerequisites or 202 false for a button job. All other outcomes follow the adapter/mode table in §8. No token, job ID or payload. |
| `pairing_status()` | Authorization boolean only. Status projections never create credentials or extend jobs. Production completion reflects only validated, durably saved authority. |

Frame HS output has hue rounded nearest-even to one decimal then modulo360,
saturation to four decimals; CT to a nearest-even integer. Frames contain no
positions. RGB adapters use the shared inherited profile, nearest-even 8-bit RGB
and brightness once. `ColourFrame` accepts already normalized samples; adapters
do not independently approximate the engine or create an execution branch.
The memory pendant's returned batch is a test receipt, not PendantSent; the
controller integration must retain v2 two-lamp receipt/scheduler semantics.

`LayoutCache`, `EffectsCache`, `Layout` and `Effects` are shared cache/projection
models. Their generic geometry/path dictionaries are extension boundaries for
the layout worker's closed-union validators, not acceptance of arbitrary raw
vendor data. Cache only complete validated, bounded published data. Normalize
numbers before `canonical_bytes`; it normalizes integral floats/negative zero,
sorts keys, preserves arrays and uses compact UTF-8. It does not repair geometry
or replace the HTTP parser's four-decimal/no-exponent validation.
`public_times` is the shared nearest-even four-place Time projection for HTTP
encoding and canonical frame hashing; animation clocks and colour precision
remain internal. Adapter dispatch runs outside the controller's snapshot lock,
and completion is fenced against a newer generation or selected route. A
definite refusal leaves the prior playback and house membership intact.
The controller calls `house.failed(intent, reason)` before invalidation to mark
only a still-owned member failed after an uncertain or partial dispatched command.
It preserves already detached/ended history. A matching-epoch, qualifying
command-specific reconciliation observation clears quarantine. A power-command
acknowledgement never clears it; default looks are refused during quarantine.

## Time, cache and safety boundaries

| Observation/work | Valid through age | Background start interval/cap |
| --- | --- | --- |
| Layout | 900 seconds inclusive | At most 300 seconds apart while paired/reachable. |
| Effect list for play | 900 seconds inclusive | At most 300 seconds apart; current reads never renew this. |
| Effects current, route health | 30 seconds inclusive | At most 10 seconds apart. Nanoleaf/Sky/WLED polling never less than 5 seconds unless explicitly invalidated. |
| Hue cached sync guard | 2 seconds inclusive | Ordered verified observations/reads at most 1 second apart, plus authoritative serialized dispatch recheck. |
| Initial HTTP response | 3 seconds from complete request | At most 2 seconds total authoritative guard-read window; no unbounded refresh or pairing work in request. |
| Button pairing job | Strictly before first-202 + 30 seconds | Poll no more than once per 2 seconds; repeat pending presses retain the original absolute deadline. |

Use monotonic times for validity and deadlines; public observed times are the
successful wall times. Age expiry keeps a complete cache as stale with reason
null; a transient refresh failure keeps it stale/device-unreachable. No cache
means null time/revision and null layout or empty effects. HA layout is always
unsupported/home-assistant. Oversize/unsafe detail is unavailable/size-limit,
never truncated; it disables the affected capability. Unknown current is
ready/unknown-current with `current=[]` when its observation/list are fresh;
known none is an explicit null effect scoped all or per WLED segment.

`AdapterError` permits only fixed contract words, renders exactly `{error:word}`
and supplies the standard status. The HTTP dispatcher still enforces the
route-specific allowed-error table. V3 uses kebab-case: bad-request, size-limit,
listed-only, unsupported, ha-unbound, layout-size-limit (400); stale, syncing
(409); internal, persistence-failed (500); sync-unknown, cache-stale, not-paired,
needs-secret, device-unreachable, ambiguous-command, mqtt-disconnected and
deadline-exceeded (503). Missing/expired required caches use cache-stale;
oversized spatial layout uses layout-size-limit; oversized body uses size-limit.
No raw exception, URL, entity, credential owner/path or auth reply reaches a
public projection, log or capture. Pendant direct alone uses mqtt-disconnected.

Listed-only is checked FIRST at the registry/controller and every adapter
mutation, including pairing; addressed controls refuse 400 listed-only with
zero job, command or local playback change. Mask house_enabled and all output/
pairing capabilities. Passive cache observations may continue if private policy
permits. Only reviewed private configuration can lift the restriction.

`connection_truth` applies listed-only, external sync, unknown guard, ambiguous
command, HA binding, authorization, firmware, ready and offline rows in order.
The controller arbitrates eligible fallback before dispatch; observation alone
never selects it. No fallback around sync, cache, ownership, throttle or ambiguous
outcomes; no automatic recovery resume. Every production callback checks its
generation/route/guard. A quarantined uncertain command needs reconciliation,
not an automatic second-transport repeat.

Production dispatch shares physical-controller buckets, capacity one/no burst:
Hue REST8/s, light writes6/s, claim/stop0.5/s, stream20Hz; Nanoleaf HTTP2/s and
bulk1Hz; Sky HTTP1/s and stream10Hz; WLED HTTP2/s and bulk1Hz; HA global calls2/s
and logical-light1/s plus underlying stricter caps. One request in flight per
controller; event stream separate. Coalesce obsolete frames, never catch up.
Honor finite Retry-After up to60s, otherwise backoff1/2/4/8/16/30s.
These are controller/transport obligations; the memory reference does no real
queueing, streaming, throttling or network scheduling.

## Pairing custody and HA reference

Inject `CredentialStore(owner,material,deadline=...,is_current=...)`. The private
store validates and atomically saves under its configured state directory only
while the generation fence remains current and the deadline has not expired.
It enforces directory0700/file0600/umask077, exclusive/no-follow regular files,
safe ownership, file-fsync/replace/directory-fsync, no caller paths and no input
logging. Return true only after durability; never return the key. Neither
`MemoryPairing` nor this skeleton writes credentials to disk. Its byte material
is synthetic; storage failure/expiry leaves paired false, never library success.
Share a job across the configured credential owner, not across unrelated devices.
Owner-provisioned HA/Sky secrets and MQTT authority have no creation job; WLED
has none. Agents never read real decrypted credentials.

`FakeHACore` accepts only health, light-service capability reads, individual bound
light/guard state reads and REST light.turn_on/turn_off. Each write requires a
nonempty explicit bound entity array and closed supported fields: brightness_pct,
transition and at most one hs_color/rgb_color/color_temp_kelvin/effect. It records
only ordinal `entity:n` call points. Subscriptions require explicit bound entities
and locally filter every event; production uses explicit `subscribe_entities`,
never unfiltered events or WS service calls. Missing effect support, supported
empty intersection, disagreement and known none remain distinct. Response
acceptance does not fabricate a state event. Private entities never enter public
layout/frame/effect/status shapes.

Both HA routes use `base.HAClient` and `HomeAssistantClient`; Sky subclasses the
shared adapter for effect-cache mapping; direct-mode refusal lives in the shared
HA parent. There is no Sky-specific transport, authority flag, admission lane or
second HA protocol.
`request(..., deadline=..., is_current=...)` returns a `DispatchResult` for writes;
reads return minimized JSON, including sorted service-field arrays after
flattening HA's collapsed field sections. The write result reports `not-sent`,
`accepted`, `definitely-rejected`, `known-partial` or `uncertain` work,
cancellation and the quarantine epoch.
Contention before a handoff uses deadline-exceeded; a scheduler collision skips
its observation.

HA correlation, immediate safety observations and direct Hue guard reads follow
[rule amendment R3](#r3-home-assistant-correlation).
[Contract §11 A6/A7/A8/A9](contract-v3.md#11-amendments-after-agreement)
governs filtered `subscribe_entities`, recovery relaxation, the optional Sky HA
route and suspected-late-write backoff. The reviewed integration assumptions
live in [ha-integration-profiles.json](ha-integration-profiles.json); the
[README](../README.md#contract-and-deployment) describes their implementation
and commissioning requirements. Association and self-echoes alone never clear
quarantine; recovery leaves playback stopped and never repeats an old command.

## Registry and conformance handoff

`LightRegistry` validates the complete 1..16-light configuration before adapter
construction: required unique pendant, closed kind/adapter/ref cardinalities,
no duplicate refs, explicit physical output ownership. Hue bridge refs alone may
repeat across disjoint reviewed outputs. Private `physical_outputs` must include
direct destinations and HA aliases so differing refs cannot bypass ownership.
Order is pendant then ASCII LightId. Factories must be inert; full wrapper-size
reservation is a controller activation gate before starting any I/O.

`build_light_entry(..., at=moment)` emits exactly the v3 Light keys with exact supplied playback
keys/settings.light. The controller supplies validated playback and holds one
snapshot lock across observations/playbacks/aliases. Top-level pendant aliases
must be copied from entries[0].playback, not built independently. Full status,
catalogue/scalar validation, size reservation, house runs, overlay durability,
operation counters and HTTP routing are integration work, not claimed here.
TODO hooks in `service/lights.py` identify the house/overlay integration points.

For house members the engine MUST route every layout, recipe, mapping and
settings repaint through `House.replan(light)` instead of advancing the
generation itself. Apply accepted
settings changes and checkpoint phase with the shared evaluator before changing
tempo, in the same bounded controller commit as replan. Replan reads the committed
effective target/layout, rechecks membership and the cached guard snapshot,
advances generation and queues an `Intent(operation="replan")` at
the current phase. Consume it through the same evaluator/rate queues as Start;
keep the existing run, start time and timer deadline. `dispatch_ready` drops an
obsolete layout batch and invokes this hook for a still-owned member. A true
return from `replan` means replacement work was queued, never device dispatch.
`dispatch_ready` returns a `DispatchDecision`: only `READY` is truthy;
`REPLAN_QUEUED` means replacement work is queued, while `NOT_MEMBER` means the
obsolete light now runs independently and the engine must repaint it through
its own path. `SKIPPED` fences obsolete/refused work. `DEFERRED` keeps ownership
and requires rescheduling under a new background budget. Fence old
callbacks and completions, and retain the adapter's separate physical-membership
and device-revision checks; replan grants no newly discovered output ownership.

`read_guard(light, at=Moment)` is a **pure snapshot accessor**, replacing the old
authoritative-read callback. It returns an immutable `GuardObservation` with the
successful observation time, selected route, ordered-continuity flag and optional
fixed safety reason. It MUST NOT perform network I/O, refresh data or wait for a
rate permit, including Start acceptance, Stop, dispatch, every replan retry and
participation staging/final preparation. The background owner maintains verified
ordered observations at intervals <=1s, invalidates them on route/binding or event
continuity changes, and never renews a timestamp on a passive read. House checks
age <=2s inclusive, order and route **only for required guards**: Hue areas on
either route, including a reviewed HA binary-sensor binding (contract §§7/9).
Absent, malformed, stale, future, unordered or wrong-route required observations
give `sync-unknown`. Pendant, WLED, Nanoleaf and Sky do not require a snapshot and
never call this accessor; installing it for a mixed inventory cannot impose a
2s guard window on their ordinary observations. Their selected-route truth and
ownership checks still apply. The engine/transport's authoritative serialized
dispatch recheck still occurs outside controller/cache locks, under its transport
permit, followed by generation/route/ownership revalidation (shared rule §6).

HTTP preflight shares its original total <=2s authoritative-read window, including
all replans/retries. Background `replan`/`dispatch_ready` work started later gets
one budget of at most 2s from invocation, including lock waits. Omit `deadline`
for that new budget; an explicit monotonic deadline only shortens the cap. A
dispatch-triggered replan and every retry share the same absolute deadline. An
expired deadline defers work without stopping a member or reporting `cache-stale`;
the engine reschedules with a new budget, coalescing obsolete frames. Never pass
an originating HTTP deadline to work scheduled minutes later. Genuine guard/cache
expiry retains its normal safety refusal. A missed committed opt-out discovered
by replan captures the member's then-look and chosen default colour, checks safety
and queues that look as Stop does. If that look is unsafe, replan and post-commit
publication both stop local output as `detached/opt-out`, with no look queued.
Budget expiry still defers. Target removal/hide remains no-look detachment.

On an uncertain write, the engine MUST atomically report the member through
`House.failed(intent, "ambiguous-command")` **before** any engine-side generation
invalidation, while quarantining/cancelling as shared rule §2 requires. Report
ordinary timer/user/foreign ends through `ended()` before invalidation, or call
`detach()` before independent playback supersedes it. These hooks fence house
work; bare generation bumps must not erase the member's failure/end reason.
Neither a replan nor clearing quarantine authorizes replay or automatic recovery.

House spatial refusals map `orientation-unconfirmed` and `invalid-layout` to
`unsupported`: these need explicit configuration/overlay repair. Absent/expired
required data stays `cache-stale`; oversize spatial data stays `size-limit`.
Native effects and end looks keep their ordinary rules without a layout.
For participation writes, hold the controller lock across final preparation,
committed-view swap and publication; final preparation checks only cached
observations, never transport reads or waits. Same-generation opt-outs use the initial
staged end look/colour. If disk I/O crossed a new run, final preparation stages
that member's current look/colour before its guard; publication consumes only
that capture. Preparation failures after durability return a repair/safety plan,
and publication reports committed with any repair flag; never turn saved bytes
into a failed HTTP write. An invalid overlay's null effective revision remains
unusable for points writes. Only explicit reviewed Reset may use the validated
current device revision through the operator/editor repair path.

Run the reusable `AdapterConformance` mixin in `tests/test_adapter_interface.py`
against each worker's injected transport/clock fixture. Current parameterization
covers all five adapters in direct and HA modes. Additionally each worker must
ship its ownership-table fixtures above, fake fault/cancellation/deadline races,
exact transformed layouts/effect IDs/scopes, complete frame bounds before
dispatch, capture redaction, zero listed-only mutations, generation/partial-batch
rejection and shared rate-budget tests. Two properties currently tested only by
the memory conformance fixtures are required per-adapter tests: Stop during
quarantine returns `not-sent / ambiguous-command / cancelled=true` without a
write; pairing and refresh never clear quarantine. No fake establishes firmware
or real DTLS acceptance. Do not weaken existing guards or claim full v3 HTTP support.

Local gates:

```sh
./scripts/test.sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p 'test_adapter_interface.py'
```

### Direct pendant: Z2M recovery profile v1

`PendantAdapter` implements Interface v2 on one private, explicit pair, upper
then lower. Construction/import is inert. Background `refresh("health")` starts
the client; pure reads never connect, load credentials or publish. Direct
authority requires successful CONNACK plus the complete QoS-0 SUBACK for both
non-shared `/set/#` and `/availability` subscriptions with `noLocal=True`.
Two additional base-topic subscriptions observe passive state for recovery;
all six must be accepted. A refused authority result revokes validation. An
ordinary disconnect preserves authorization but invalidates health and queued
output. Control refuses `mqtt-disconnected` when disconnected, under the shared
ordered truth (including quarantine). Periodic health requires an actual fresh
broker SUBACK (reaffirming the same subscriptions); `is_connected()` alone never
renews the 30-second success clock. A skipped/expired observation retains its
old success time and stays due under the polling floor. A request is judged by
its own captured time. A renewal that lands before its check is newer than that
time; the reading it replaced then still counts, for its own 30 seconds, but only
if nothing happened since that reading: no `/set` from another sender, no lamp
report except ON during our own running programme, no loss or return of a lamp or
the broker, no look or correction. Otherwise the older request stays refused, so
it cannot relight lamps somebody turned off. The controller ending or replanning
its own run is no such change. Off (Stop, house stop, end of a timer) is always
safe and is judged by the present health instead. Disconnect and lamp
availability offline pause output without a foreign end, preserving the v2 run.
The controller retains its run/settings and resumes with a fresh first frame
after connectivity, subscriptions and lamp health recover; queued old frames
are fenced. Reconnect callbacks never publish a cached frame: the owning engine
requests the current frame at its resumed phase, as inherited from v2. A QoS-0
publish accepted into Paho's local queue but lost before confirmed handoff is
still uncertain, even when reconnect marks its receipt lost. It cancels output
and requires quarantine reconciliation; clearance leaves playback stopped and
never repaints automatically. A fresh explicit intent is required in that case.
HA selection/fallback belongs to the separate HA
adapter; this direct binding refuses it with `ha-unbound` without changing route.

Paho uses callback API v2, MQTT v5, QoS 0, retain false, queue setting 2,
one-to-two-second reconnect delay, clean-start sessions and file-provisioned
credentials, retaining the producer conventions. Publications are serialized.
The production dependency profiles are exactly Paho 2.1.0 and 2.2.0 **without PySocks**. Other
versions/proxy-capable installations refuse `unsupported` pending profile
review. In the reviewed [2.1.0 source](https://raw.githubusercontent.com/eclipse-paho/paho.mqtt.python/v2.1.0/src/paho/mqtt/client.py)
and [2.2.0 source](https://raw.githubusercontent.com/eclipse-paho/paho.mqtt.python/v2.2.0/src/paho/mqtt/client.py),
that absence disables proxy selection before environment/default proxy lookup;
the adapter never prints or changes proxy configuration. Transport is raw TCP,
without TLS/WebSocket/file wrappers, redirects or per-command client retries.
The review covers socket/zero-linger closure, private QoS-0 queue and receipt
semantics, callback order, reconnect settings, MQTTv5 noLocal, suppressed
exceptions/logging and loop-thread retirement. A dependency refusal emits one
`pendant.unsupported-mqtt-library version-class=other|reviewed` warning per
adapter start, with no raw values. Polling retries remain refused without
repeating the warning. Status follows §2's ordered table: before broker
validation, absent pairing authority yields `state=unpaired` and
`connection.blocked=not-paired`; with previously validated authority, the
dependency refusal yields `state=unsupported` and `connection.blocked=unsupported`.
The dependency check never grants pairing authority. Higher-priority listed-only,
sync/guard and quarantine rows retain precedence.
There is at most one unresolved pair and one drain record. The queue setting
is retained as a ceiling configuration, not treated as proof that a QoS-0
packet cannot be buffered. Credentials are opened no-follow/nonblocking, with
bounded reads of a service-owned single-link regular file, mode 0600, in a
service-owned 0700 directory. Raw auth, paths, topics, refs, exceptions and
protocol debug output never enter public receipts/logs. Deployment authority is
never read by an agent. Recovery files have the same custody, plus atomic
same-directory file-fsync/replace/directory-fsync writes. An explicit empty
private journal is the commissioning initializer; missing, corrupt or
binding-incompatible existing state fails closed, without automatic repair.
Credential startup refusal emits one `pendant.not-paired check=missing|custody|parse`
warning per failure episode. These are fixed check classes, with no exception text
or private values; polling retries do not repeat it, even if the check class changes.
A successful credential parse re-arms the warning before client creation, including
when the subsequent connection fails. Credential repair remains retryable.
Refusal clears any earlier pairing authority and health, so status
uses the existing `state=unpaired` and `connection.blocked=not-paired` under the
ordinary guard precedence; the MQTT field keeps its connected/disconnected enum.

The classification boundary is deliberately conservative:

| Paho boundary | Component classification |
| --- | --- |
| Validation, permit, original deadline, ownership or connection refusal before `publish` | `not-sent`; no publication. |
| `MQTT_ERR_NO_CONN` (4) | `not-sent/mqtt-disconnected`: no socket and nothing enqueued; prior accepted components remain accounted. |
| `MQTT_ERR_SUCCESS` (0) from threaded QoS-0 `publish()` | Queued only; wait within the original context for the complete network handoff. |
| QoS-0 `MQTTMessageInfo.is_published()` succeeds and returns true | `accepted`, confirmation `handoff`; this proves local network write, never broker/application/device receipt. |
| Entered `publish`, but exception/nonzero return other than 4, disconnect, cancellation or expiry before confirmed network write | `uncertain`; quarantine the pair and classify any unsent lower component separately. |
| Upper accepted, lower proven unsent | `known-partial`; no complete frame or PendantSent. |
| Both confirmed written, completion later fenced | `accepted` with cancellation/error and both components retained; no frame. |

In both reviewed Paho versions, threaded QoS-0 publication queues on success;
code 4 returns before queueing. `MQTT_ERR_QUEUE_SIZE` (15) applies to QoS>0's
message queue and is unreachable for these QoS-0 calls. `is_published()` raises
for a nonzero receipt code. Reconnect marks queued QoS-0 packets lost (code 7,
`MQTT_ERR_CONN_LOST`), marks their receipts published and discards the queue.
Those packets do not survive reconnect. Bytes already handed to the old kernel
socket and downstream broker/Z2M queues remain the relevant late-write vectors.
The adapter conservatively retires the whole uncertain client: zero-linger RST
fences remaining kernel output, while S covers the attested downstream queues.
Descriptor closure is checked immediately; an already-closed socket (descriptor
−1) is established closure and must not be reconfigured or closed again.
Bounded background
work joins its network loop before the **entire client is retired**. No private
Paho queue is edited. A tainted/stale
socket-open/CONNACK callback closes/refuses the socket instead of authorizing
reconnect. A replacement client is a new object; it never receives the old
outgoing queue. No old command is repeated. The socket is fenced immediately
on uncertainty because QoS 0 has no application reply to wait for; its receipt
and the one-request accounting permit remain retained through the direct
30-second drain bound from the original deadline. A confirmed late local
receipt can reclassify accounting earlier, never clear quarantine. An abort
whose socket/loop closure cannot be established remains quarantined/draining.
Normal `close()` after completed exchanges disables abortive linger, requests
MQTT DISCONNECT, then joins the network loop within a bounded background job.
Only tainted, pending or interrupted work uses the abort path. Graceful close
does not provide abortive-close evidence and sends no additional look.

The recovery policy is an adapter-specific A7 availability relaxation for
review, not an ordering or firmware proof. Enabling `Z2MRecoveryProfile` requires
an operator-reviewed, versioned private attestation for the **installed** broker,
Z2M converters and lamps. Its closed `z2m-direct-v1` fields describe bounded
broker queue, admission queue, attempt count/timeout/backoff, deferred work and
device allowance (at least five seconds). All must be finite. For transition T:

```text
S = broker_queue + admission_queue + attempts * attempt_timeout
    + (attempts - 1) * retry_backoff + deferred + T + device_allowance
W_k = max(S, min(2^k * S, 600 seconds))
```

T is the largest possibly effective transition in the affected batch. Unknown
or unbounded downstream admission, retries, offline delivery or firmware queues
make this profile ineligible. No generic Z2M timing defaults or real installation
values are asserted. The synthetic fixture has S=17 seconds for a two-second
look; it is test data only. S starts conservatively after drain retirement;
startup restarts it from a new monotonic origin. A suspected late-write window
starts at the suspicion itself. Device boot/restart has no shortcut.

After the window, an explicit `/get` batch begins the evidence observation.
Each read publication waits for asynchronous QoS-0 handoff within the original
context; a failed/expired read resets the observation. Disconnect/offline also
invalidates the observation so reports cannot bridge a continuity gap.
Both bound base topics must supply nonretained, complete device-derived power,
brightness, colour mode and the corresponding HS/CT fields, with healthy MQTT
subscription continuity and neither lamp known offline. Reconciliation records
only normalized `up`/`down` state, no transport identifiers. Equality, timestamps,
retained availability, unrelated health and an optimistic echo cannot qualify.
`get_device_reads=true` attests an installed-converter fixture proving every
required field is physically read and every eligible complete report is device
derived; `optimistic=false` and `cache_state=false` are mandatory. XY-only or
incomplete reports are ineligible in this version. `report_delay`, hue/saturation
tolerances and integer brightness/mired tolerances are also private reviewed
profile inputs, covering installed quantization, clipping and native fades;
the fixture numbers are not production defaults. Complete reports must arrive
inside the observation's 30-second validity window; an old complete pair does
not qualify on a later tick. The
[Z2M device options](https://www.zigbee2mqtt.io/guide/configuration/devices-groups.html)
document optimistic state updates and report coalescing; these behaviors require
explicit review, not a provenance inference from a recent MQTT message.
On the profile path, without the required evidence, quarantine stays in place. A matching epoch is
retired durably before atomic clearance, marked `cleared_by_relaxation`; playback
and frame stay stopped/null even when actual state differs from intent.

**No-profile recovery (contract v3 §11 A10).** Only the direct pendant without
an attested Z2M recovery profile uses this weaker v2-style guarantee: quarantine
holds for at least 600 seconds after ambiguity, then the next explicit owner
Start, look or power intent clears it and sends that full-state batch once.
There is no automatic resume or replay, and a late write can still land after
the window. Refresh, background ticks (including animation and timer looks),
foreign observations, pairing and unproven matching reports never clear it.
The old client must still be fully retired; failed retirement or an untrusted
journal stays blocked. Readers retain `blocked=ambiguous-command` until the
clearing intent, then use normal state; there are no new fields or words.

The private no-profile journal records the wall-clock window start and a
checkpoint of its remaining duration, wall and monotonic clocks and boot
identity. Elapsed credit is the smaller nonnegative clock advance. A wall jump
cannot shorten the hold. A process restart on the same proven boot preserves
the remaining window, guarded by monotonic elapsed time. Across a reboot,
unknown boot identity or a reset monotonic clock, the last durable remaining
duration is retained without downtime credit. This conservative case may
extend the hold. Pre-A10 or unclassified pre-send crash markers have no proven
window start and receive a fresh 600-second hold. An expired hold remains armed
across restarts until explicit intent. The clearing intent atomically replaces
the old pending journal with its own durable pre-send marker before publication.
The profile path and its A7/A9 evidence and monitoring rules are unchanged.

Before each control batch, a durable potentially-effective marker precedes any
Paho call. Startup quarantines every unretired marker. Storage jobs are bounded
by the supplied original context; one timed-out save is retained and cannot be
overtaken. Injected stores implement `save(value, *, deadline, is_current)` and
fence atomic publication after slow staging, as `PendantRecoveryFile` does.
It never schedules a publish when it later completes. Private journals
persist k, last-suspicion time, epoch, bounded incidents and still-active cleared
commands. Monotonic values are never restored. Restart conservatively uses a
fresh 24-hour reset origin and diagnostic interval. For ten minutes, a new full
device transition matching a cleared command and differing from the current
intent triggers one suspicion per cleared batch: cancel without a look, log the
fixed local-id/k code, persist the next epoch and k, and recover again after W_k.
An unchanged report is the new baseline, never a repeated incident. The
diagnostic history is bounded at 128; admission refuses instead of dropping an
active entry. No suspicion disables recovery permanently.

Every nonretained foreign `/set` command, including an opaque/oversize command,
immediately fences queued work and calls `on_foreign()`. Device-derived
power/brightness divergence also cancels without a look; settled colour
contradictions outside the reviewed report/transition
window and tolerances cancel too. Intermediate fade reports stay unclassified.
Delayed reports of a preceding accepted Off are correlated per lamp through
that Off's original transition plus `report_delay`, including after a new Start.
Such reports do not end the new run as foreign; an uncorrelated Off still does.
The controller callback records `last_end` foreign/none for a running
pendant. Retained `/set` commands are ignored as in v2. The controller retains
v2's debounced foreign-summary policy and calls `correct_bare_on("up"|"down",
context=...)` only for its eligible bare-ON correction. That dedicated per-lamp
method sends exactly `{"color_temp":427,"transition":2}`, with neither state
nor brightness. It uses the same durable marker, deadline, permit, supersession
and uncertainty handling as other writes. An untouched lamp is represented by
null in that private two-slot recovery marker; complete pair markers retain
their existing shape. The adapter does not schedule corrections from opaque
commands. With an eligible profile, initial accepted animation asserts on and
brightness; later frames omit state and unchanged brightness.
`colour_preserves_power=true` requires an installed-device fixture establishing
that those colour-only writes preserve power. Without a profile, every animation
frame instead retains the inherited v2 `state:ON`, brightness and HS/CT payload,
including the original native-fade horizon or 0.3-second cut. Contract v3 §1 and
the §4 Pendant row retain this pendant scheduler; v2 §4 specifies its full-state
payloads. This baseline applies to pendant without an eligible recovery profile
and takes precedence over R4's general initial-assertion rule. A detected foreign
command cancels playback and queued work without a look; no later animation
frame may overwrite it. No observed divergence is repaired by reasserting output.
An undetected intervening change can still be overwritten, as in v2; a profile
is required to establish colour-only writes and device-report provenance.

Without a profile, v2's one-time OFF correction is also retained. If the first
foreign command arrives within one second of the last frame/warm-look handoff
(including a frame handed during arrival), each lamp whose effective final
summary is OFF receives exactly one `{"state":"OFF"}` after the 0.7-second
last-command debounce. A later ON suppresses that lamp's OFF correction. The
dedicated `correct_off(lamps, bare_on=..., context=...)` method shares the normal
journal, permit, deadline, look floor and uncertainty gates; a mixed OFF/bare-ON
pair is one dispatch. Corrections never clear A10 quarantine or resume playback.
After Paho returns rc 0 on this path, its receipt wait is bounded by the original
deadline, readiness and taint, rather than foreign generation changes. A known
handoff fences the next lamp without quarantine; actual receipt uncertainty
still quarantines. No-profile callbacks enqueue immutable summaries without
taking `api.lock`, so the Paho network thread can complete receipts while paint
holds the controller lock. `process_events` merges them under that lock before
classifying a cancelled frame completion, preserving the foreign/none end. If a
concurrent scheduler merges first, correction still accounts for the later
handoff. Known handoff markers retire after controller cancellation within the
original deadline; this bookkeeping cannot publish output.

**OFF-report detection (contract v3 §11 A11).** Pendant without an eligible
recovery profile treats a nonretained device state report of OFF for a configured
owned lamp during a run as another foreign stop, with `look:none`. Before the
first owned frame and while idle, reports never cancel adapter work.
Ignore OFF reports for a lamp until 1 s after each of the service's own OFF writes to it is handed off, plus that write's transition clamped to 1-2 s: 2 s for the correction OFF, 3 s for the 2 s OFF looks, never more than 3 s. A person's OFF inside this window is ignored. This is harmless: the window only follows the service's own OFF, and a /set from the person is still detected. This also applies across a quick Start; a missing transition counts as 0. Another sender's OFF is reported late as well: after its OFF or TOGGLE `/set` command for a lamp, ignore OFF reports for that lamp while a run owns it, until 2.7 s after the command arrived (the 0.7 s debounce plus the 2 s correction window). Where the service's own window also applies, the later end counts. Both windows are judged when the adapter processes the report. Every new command still ends a run at once, also inside the window; only a late report cannot end a run started after its command. The price: an OFF known only from a report, without a /set, is ignored inside the window, so a run started in between continues. A report ignored only by this window remains evidence for a pending correction, as while idle; a report inside the service's own window is still dropped entirely.
A report alone publishes nothing. Under M1, an OFF report suppresses
that lamp's pending one-time correction (OFF or bare-ON) only
if no later ON report for the same lamp arrives before the correction is due.
That later ON exposes the late-frame race and permits the single correction.
Reports neither extend the 0.7-second debounce nor record a second end,
create another correction or resume playback: at most one correction per lamp,
never a loop. ON and colour reports, including an ON replay from a Z2M startup
cache (`cache_state=true`), leave an active run alone; an ON report only updates
the report evidence for an already pending correction.
This is detection only: no wire change or new reason word. Eligible-profile
recovery, correlation and divergence detection keep their existing behavior.

No-profile detections are queued with a run epoch that changes only on a new
Start or a stop, including the equivalent house lifecycle boundaries. Settings,
layout, recipe and replan generation bumps do not discard a person's queued
OFF. A newer run or stop fences the older detection and its correction.
During those continuing-run frame handoffs, existing no-profile lamp ownership
survives the service's own cancel or frame clear until replacement. The engine
merges queued detections before admitting that replacement; ordinary cancellation
still clears ownership, and a handoff never acquires an unowned lamp.

`apply_colours` handles a complete pre-evaluated fixed pair with a 0.3-second
cut. Native-fade integration uses `apply_step(settings, phase, programs=...)`,
which calls the original `farbspiel.step_payloads` without another curve. The
owning engine must retain `step_delay`/interval, still scheduling and explicit
generation handling. `pendant_snapshot()` supplies actual normalized complete
PendantSent plus lamps/MQTT. Internal complete batch receipts have `handoff`
confirmation; `read_frame` still refuses `unsupported`.
For A10, `start=True` marks only the first frame of an explicit Start on either
colour method; continuations leave it false. `owner_intent_truth(at=...)` is
pure admission for that intent and never changes reader truth or clears state.
`set_power` defaults to `owner_intent=False`; explicit owner power/look paths,
including `/api/stop` and house looks, pass `owner_intent=True`. Background timer
looks pass false. Bare-ON and OFF corrections never qualify.

`build_runtime_adapter(row, *, clock=..., on_foreign=...)` consumes the private RuntimeLight shape:
`row.public.adapter/devices`, `row.endpoint.address/port`, `row.credential.path`
and `row.options.pendant_topics`, `pendant_recovery_file`,
`pendant_recovery_profile` (the profile constructor fields). Endpoint defaults
are loopback/1883. Factories perform no I/O and refuse construction without an
explicit callable shared runtime clock and foreign callback; there is no silent
wall-clock/no-op fallback through optional row attributes. Scheduled
`tick(context=...)`, with its dispatch result inspected, is a hard admission
precondition: context-free ticks cannot retire a drain. The owning runtime must
admit pendant and these private options, provision its journal, register
`close`, schedule that tick alongside refresh/reconciliation, and use the
native-fade seam/PendantSent. Transport failure while validating pairing returns
`device-unreachable`; an explicit authorization refusal remains `not-paired`.
The engine retains the existing pair-only still/retry seam; per-lamp retry of
native frames requires an owning-engine policy review before admission.
These are integration gates, not changes to the HTTP schema or an assertion of
installed firmware, broker ACL, queue-bound or hardware commissioning evidence.

Pendant tests include the gate-derived loopback MQTT v5 broker and real Paho
2.1.0 paths. CI installs the pinned dependency. Local runs explicitly skip real
MQTT checks when Paho is unavailable or the sandbox denies loopback binding;
isolated receipt/queue tests remain available without a broker. The ordinary
reconnect test waits for both first-frame commands to reach the broker before
dropping the connection, then pins engine-requested repaint without a foreign
end. A separate deterministic test drives real Paho enqueue/drop/reconnect
against in-memory sockets and pins uncertainty, retirement, reconciliation and
absence of replay when a queued command is lost.

## Hue bridge guard, TLS and reconciliation

This adapter-specific evidence and integration guide is subordinate to the
binding shared adapter rule below and to contract v3. It changes no wire shape.

`HueBridge.direct_paired` is a read-only boolean for validated direct bridge
credentials, independently of the selected output route. HA can project it
without constructing a direct Hue adapter. `bridge.guard_for(binding, at=...)`
returns `(known, external)` for an explicit reviewed `HueBinding`, including
all overlapping entertainment configurations. These are committed snapshots:
no I/O, pairing, registration or route selection. HA passes them to its
`RouteObservation`; its own authority/binding still determines `paired`.
The scheduler calls `bridge.refresh_guard()` at intervals no greater than one
second even for HA-only bindings. It performs a passive, budgeted, bounded CLIP
read; a scheduling refusal preserves observations, while an actual required
guard failure invalidates authority and cancels dependent local output.
Without direct guard observations an otherwise authorized HA Hue area remains
`sync-unknown`; known foreign activity remains `syncing` after guard expiry.
These hooks never authorize an HA command or lift listed-only policy.

Construct the HTTPS transport with a private IP endpoint, lowercase 16-hex
`bridge_id` and the matching configured bridge MAC (`bridge_mac`). The ID must
be the MAC with `fffe` inserted between the first and last three octets. TCP
connects to the IP; TLS authenticates the bridge ID as `server_hostname` with
chain and hostname verification. `hue.py` embeds the legacy Philips and current
Signify public root certificates from the [vendor HTTPS guidance](https://developers.meethue.com/develop/application-design-guidance/using-https/),
using the [OpenHue public mirror](https://github.com/openhue/openhue-go/blob/main/certs.go).
No system CA or verification-disabled fallback is used. A private injected
context must retain `CERT_REQUIRED` and hostname checking; tests trust only a
committed public test-only CA and server credentials. HTTPS runtime tests use
Python `ssl`; the DTLS loopback gate invokes an OpenSSL PSK server. TLS failures refuse
`device-unreachable` before any write. Construction with no identity remains inert and cannot connect. Share
one `HueBridge` per physical bridge; duplicate live transport/bridge identities
are refused so guard, credential custody and rate budgets cannot split. For
in-process reconfiguration call `bridge.close()` first: it refuses active I/O
or drains, cancels local work without a remote release, persists recovery and
makes old adapters inert before retiring the registry entry.

`build_runtime_adapter(row)` is the optional owning-module construction seam.
It also accepts the runtime's private construction context, using its clock,
close registration and generation-fenced cancellation hook. The row supplies
`public.adapter`, numeric `endpoint.address`/`port`, `credential.path`, and exactly
three required private options: `bridge_id`, `bridge_mac`, and
`recovery_directory`, plus an optional `binding` (the complete `HueBinding`
dataclass shape). Disjoint areas share one live bridge
and its budgets when configured with the same credential owner; the host retains
that owner in its controller permit table. Conflicting owners/identities or
overlapping outputs refuse. Construction
does no network or credential I/O. Lazy authority reads require an owned 0700 parent,
an owned single-link 0600 regular file, and no symlink in the path. The file
contains `application_key` and `client_key`; inline authority is refused.
The host must admit these options and schedule guard/event/pairing work.

Omitting `binding` constructs `HueBridgeOnlyAdapter`. Supplying null, partial or
invalid binding data still refuses; bound-area validation and ownership rules
are unchanged. This adapter shares the same `HueBridge`, authentication,
link-button job and endpoint-keyed durable authority, but never registers in the
bridge's output/recovery set or acquires a lease. Pure truth uses §2's ordered
projection with `supported:false`: before authority, `unpaired/not-paired`;
after validated authority, `unsupported/unsupported` with `paired:true` and
`direct_paired:true`. Guard knowledge is irrelevant to a row with no outputs;
it never claims an area's streaming ownership. All output capabilities remain
false, pairing stays `link-button`, layout/effects are
`unsupported/not-supported`, and all output methods return
`DispatchResult(not-sent,error=unsupported)`. Local cancellation only advances
the generation; no bridge write, journal, frame or physical output exists.
Refresh may authenticate read-only bridge observations; pairing uses the exact
bound adapter's 202/30-second/pending-reuse and persistence code.

The runtime may replace the exact empty bridge-only fingerprint with its first
bound fingerprint in the existing light state directory, only if all other
physical/route fields match and `journals:[]`, `legacy:null`. This one-way fresh
transition retains the controller authority path, which depends on endpoint,
not the binding. Bound-to-bound, bound-to-bridge-only or physical/route changes
retain the existing refusal and recovery evidence. A row without a binding must
not prevent the remaining inventory from constructing or controlling its lights.

`scripts/hue-binding-readout.py` is the stopped-service, read-only operator seam
([procedure](../README.md#hue-bridge-only-pairing-and-binding-readout)). It uses
the runtime config/state parser and runtime lock, stored-authority custody and
the bounded verified Hue transport. It resolves every entertainment area to a
candidate with the exact accepted `HueBinding` JSON shape. Generic names, kinds,
roles and deterministic channel/strip ordering require operator review; this
does not infer an allowlist or validate a physical TV layout. The existing
two-channel strip-order minimum remains unchanged; unrepresentable or unresolved
areas refuse the complete readout without partial output. Output is exclusively
created as `0600` in an owned `0700` directory with no symlink or overwrite;
stdout contains only counts or fixed refusals, never identities or authority.

Construction creates a `hue_stream.HueEntertainment` lifecycle. When streaming
is enabled, construction probes OpenSSL once; the process memoizes both
successful and failed library loads. Stream support and spatial capabilities
require a successful probe. Guard observations, snapshots and status never load it.
The runtime uses the existing complete guard timestamp for house preflight;
identity lookup or codec setup cannot renew that observation's freshness.
Guard reads look up the private identity only when streaming is enabled. A
failed identity lookup leaves it unknown without failing the guard read or
revoking authenticated CLIP authority; every active streamer then counts as
foreign (`syncing`). Sparse inactive area events without `active_streamer`
clear the cached streamer for both own and foreign activity. Such events never
renew the complete guard timestamp or finish release across an event gap.

The global lock order is `HueBridge._lock` before `HueEntertainment._lock`.
Stream code calls adapter/current and dispatch fences before taking its lock;
inside it, send/install checks use only local session and claim state. Guard
reads, cancellation and event ingestion may take the bridge lock and then the
stream lock. Session writes/close serialize under the stream lock and cannot
call back into bridge guards, adapter truth or controller fences. A frame write
has at most 0.25 seconds, also capped by the remaining receipt deadline, because
cancellation can hold the bridge lock while waiting for that write to release
the stream lock. A stalled peer must not hold up bridge-wide cancellation for
the full request budget; close remains one nonblocking best-effort attempt.

Every production HTTPS PUT rechecks its generation and guard fence after TLS
connect and before the first request byte, including ordinary light PUTs. A
stale ordinary light PUT is refused as `not-sent / sync-unknown` with no bytes
written and no uncertain-command quarantine.

Production **never sends CLIP Stop**, including on errors, takeover, event loss,
shutdown, timeout or restart. The private HTTPS stream lane admits only the
exact body `{"action":"start"}`; generic callers cannot send entertainment
actions. The private application UUID comes from authenticated `GET /auth/v1`.
Every claim requires a complete authoritative observation at most two seconds
old: the selected area and every overlapping area must be inactive with no
streamer. Start then requires authoritative readback of matching `auth_v1`
ownership. A foreign owner refuses and cancels local work; missing ownership
is `ambiguous-command` and quarantines. Start uses the bridge's 0.5/s budget;
reads use its 8/s REST budget and retain the original receipt/guard deadlines.
Ordinary frames cannot resume cancelled output; only explicit new Start uses
`apply_colours(...,start=True,context=...)`.

The release ordering procedure is:

1. Under the stream lock, stop frames, send one best-effort nonblocking DTLS
   `close_notify`, and free the session. Remember the private identity and mark
   the area releasing. Do not wait, retry, keep alive or issue CLIP Stop.
2. Own-residual activity (matching identity with no live session, also after a
   restart) is known activity, with `blocked=null` while the normal guard is
   fresh; it is never external `syncing`. The identity stays private. Start for
   that area or an overlapping area refuses `503 sync-unknown` at dispatch,
   without changing the status projection. A known foreign streamer takes
   precedence and refuses `409 syncing`. A new Start cancels any pending look.
3. Keep only the latest default/off look pending under its requested area,
   including when it overlaps another releasing area. Retain it until all
   matching releases time out or all have been observed inactive. Member-light
   state changes belong to their ending session until its inactive observation;
   topology changes still invalidate the binding. Another streamer means
   `syncing` and drops the look. No look can override a foreign streamer.
4. A fresh authoritative collection or ordered area event showing inactive
   returns release to idle. The scheduler sends the pending look through the
   ordinary two-second guard and request fences, with a two-second fade.
   Events after loss require an authoritative collection before they can finish
   release. No event handler performs the look's network I/O.
   A complete collection also retires deleted areas: cancel their local sessions
   and discard their claims, release state and pending looks. Sparse events do
   not imply deletion of other areas. A deleted area cannot block a surviving
   disjoint area on the same bridge.
5. At 15 seconds without inactive, drop the look and emit one fixed diagnostic,
   `hue-release-timeout`. `last_end` is already recorded. Continue refusing Start
   until inactive is observed; never escalate. Restart does not resume a stream.

`reviewed_nonstealing` remains **false** in production. The separate private
process flag `LIGHTYCON_HUE_STREAM_COMMISSIONED=1` opens the lifecycle only after
operator commissioning; absent or any other value leaves streaming closed.
Restart the service after changing this flag. Before enabling it, record
physical bridge/firmware evidence that Start on an active area preserves the
existing owner, that `close_notify` and lost-session timeout lead to inactive
(with measured durations), and what member lights do at session end. Synthetic
fakes and loopback DTLS tests provide no commissioning evidence. There is no
public API field or credential writer for opening the gate.

`hue_dtls` binds OpenSSL 3 through ctypes with DTLS 1.2 and
`PSK-AES128-GCM-SHA256` exclusively. It sends HueStream v2 RGB16 frames to the
configured numeric bridge address on UDP 2100 at at most 20 Hz. An encoder
accepts at most 20 channels (192 bytes), and the write boundary enforces the
same byte ceiling. Bindings with more than 20 channels advertise `spatial=false`
and refuse streaming before any claim. There is no discovery, protocol debug logging, automatic
retry or frame replay. `LIGHTYCON_LIBSSL` and `LIGHTYCON_LIBCRYPTO` overrides
must be absolute paths to matching OpenSSL 3 libraries; paths are resolved
through `realpath`, and macOS `/usr/lib/` compatibility stubs are rejected even
through symlinks. Without overrides, platform library discovery is used only
once; unavailable, mismatched or incompatible libraries leave streaming
unsupported until a process restart. macOS discovered bare names are refused
before loading. `struct timeval` uses native `long` seconds, 32-bit microseconds
on macOS and native `long` microseconds on Linux.

Hue implements Interface v2: output, pairing, refresh and reconciliation accept
the original `DispatchContext`; missing, expired or superseded contexts refuse
`deadline-exceeded`. The HTTP controller captures receipt plus three seconds,
including its queue, locks and response completion; the adapter never restarts
that budget. All authoritative guard calls in one operation share an absolute
window ending at `min(context.deadline, guard_window_start + 2 seconds)`.
Known claim/release pacing waits precede that window, inside the receipt budget.
Expiry fences late acceptance, including frame serialization. The cache lock
covers bounded snapshot/commit work, never network I/O, rate waits or controller
callbacks. Each physical request uses a separate capacity-one permit, released
between batch components; stream sends use that permit too. Non-preemptible
mutations are bounded to one second. Permit waiters are bounded by the original
deadline, outside snapshot locks;
scheduled observations have FIFO priority over controls. A skipped guard/current
read stays due and reserves the next opportunity before dependent writes; a
control may service that observation within its own deadline. A local scheduling
refusal is `deadline-exceeded`, never `sync-unknown` or a health failure. It
neither changes successful times nor ages a good layout. Health/current and layout
failures affect their own
surfaces; a missing bound member, revoked authority, takeover or guard failure
cancels immediately. There is no two-failure offline threshold. Health still
expires after thirty seconds without a successful observation.

Every adapter mutator returns `DispatchResult`, preserving the internal outcomes
one for one (`known-partial-result` becomes shared `known-partial`), ordered
component classifications including skipped remainder, cancellation and epoch.
Uncertain results retain higher-precedence `syncing` or `sync-unknown` words.
`snapshot()` exposes detached quarantine, reconciliation and bounded late-reply
accounting; controllers consume returned results instead of exception metadata
or a last-dispatch side channel. The injected
bounded `on_cancel(outcome)` callback lets the controller invalidate its own
generation and discard unsent work; it runs outside the cache lock. The controller
consumes `outcome.end_reason == "foreign"` by ending the current run through its
existing foreign-end hook, recording `last_end` foreign/none without a look.
Recovery leaves playback stopped; only an explicit new Start resumes it. The
controller must consume cancellation and associate quarantine with its reviewed physical
outputs across routes. `is_current` fences playback; the independent bounded
`is_binding_current` fences route/binding/ownership during reconciliation after
playback has been cancelled. Neither callback may perform network I/O.

CLIP light PUT requires the matching resource acknowledgement in a validated
`errors`/`data` envelope. HTTP status alone, malformed bodies, generic upstream
errors, and bodyless 204 do not resolve a Hue write; bodyless success semantics
of other adapters are independent. Validated CLIP client refusals and explicit
pre-send failures do not quarantine. Accepted components and uncertain sends
remain accounted for when a later batch component fails; partial work never
publishes a complete frame. A closed mapping of the documented CLIP delivery
warning strings logs `clip-delivery-warning` only. Unrecognised warnings map to
`clip-warning-unknown`; an acknowledgement with an unrecognised error is treated
as partial evidence. No raw description, identifier, resource, URL or value is
logged. Bridge acceptance with a delivery warning never proves physical delivery.

Uncertainty creates an immutable quarantine epoch for the binding and uncertain
dispatch ordinals, invalidates playback and stops local stream transmission.
Only an explicit `reconcile(epoch=..., context=...)` job can clear that exact
epoch; pairing and ordinary refresh never clear quarantine. Its snapshot records
the normalized actual state and whether clearance used A7 relaxation. The passive injected
`reconciliation_fence(binding, dispatches=...)` must attest that all potentially
effective old writes, including transitions, have finished **before** the
configuration and light reads start. Stream work also needs that proof from the
reviewed stream implementation. A fence is a bounded local evidence lookup,
never an unbudgeted network request. `HueHTTPS` supplies no such proof for an
unresolved timed-out request: unsupported ordering evidence stays quarantined.
The synchronous in-memory fake supplies a fence solely for its own model.

Contract §11 A7 also enables the named Hue availability relaxation, independently
of proof-based clearance. A timed-out CLIP PUT keeps its connection and one-request
capacity until a validated reply or D = caller deadline + 30 seconds. Late replies
are classified by `_write_class`, independently of the cancelled generation, and
reported in bounded `late_results`; they never publish a frame or clear an epoch
alone. The transport sets and verifies `SO_LINGER(1,0)` before TLS. After a fully
consumed response it verifies `SO_LINGER(0,0)` immediately before closing and may
send a nonblocking TLS close_notify, so the peer sees a graceful close. An
incomplete exchange retains linger-0, uses raw-socket SHUT_RD, and never sends
close_notify. A raw file reference retains the descriptor even when HTTP detaches
a `Connection: close` socket or releases the response wrapper during reading.
The worker closes response and file wrappers plus the original descriptor,
verifies closure, and never reuses
a connection. Direct `http.client` transport has no proxy, redirect or retry path.
Early EOF or malformed replies cannot shorten D. A caller timeout before any
byte is sent atomically prevents later background transmission and remains
`not-sent`. Only verified closure after the applicable drain allowance starts
S = 5 seconds; then a complete evidence-row read
started after S may clear the matching epoch, recorded as `cleared by relaxation`.
For a slow but healthy PUT, a validated late reply closes the connection and
starts S at that verified closure, using the adapter's current-process monotonic
clock. The next matching-epoch reconciliation read after S can clear it; polling does not add another
five seconds, and a valid reply need not wait the unused part of D. The one-second
caller PUT bound and original request deadline still apply. An unresolved or
malformed reply still needs the full drain allowance before S; worst-case recovery
is caller deadline + 30 seconds + 5 seconds + the next qualifying observation.
An unverified close cannot start S. Unreviewed stream completion remains ineligible
for relaxation; it still needs the reviewed stream fence and ownership evidence.

Production construction injects `HueRecoveryJournal` through `HueBridge(recovery=...)`
with an existing owned 0700 private directory. Records are 0600, no-follow regular
files, keyed by physical outputs, with file fsync, atomic replacement and directory
fsync. Lifetime file locks cover each physical output even across changed
groupings. A new grouping cannot hide an overlapping unresolved record. They contain converted nonsecret work, binding fingerprints, dispatch serials,
epochs, cancellation/recovery state and diagnostic monitoring, never credentials,
endpoints or raw replies. Every mutation is marked durably before transport entry.
Without a journal production dispatch refuses `internal` on Start/Stop. A journal
failure before transmission or after a known result also maps to `internal` on
these routes; an already uncertain result retains `ambiguous-command` and the
higher-priority sync safety words. It never escapes as `persistence-failed` on a
control route. Identical recovery records skip replacement/fsync; every changed
pre-send marker is still durably saved before transport entry. A missing new
record represents an unused output; malformed state or a torn pending replacement
is quarantined and requires review. Unretired work is quarantined on startup. A
previously persisted verified closure starts a new five-second window. For a
production CLIP light PUT that was open at the crash, acquiring the journal's
exclusive lifetime output locks proves the previous owner is gone; its production
sockets carried `SO_LINGER(1,0)` before transmission and process exit closed them
abortively. The new bridge's startup time (conservatively no earlier than process
start) is the verified close time for a fresh S. Only the subsequent full evidence
observation may clear quarantine. This startup inference does not apply to an
unknown transport or to claim/release/stream completion. No previous process
monotonic timestamp is reused. Status never projects ready until recovery is loaded,
including when shared guard/health caches already exist; status performs no
journal I/O. Restart alone is never a completion or device-restart barrier.
The controller must keep this state with
the physical outputs across routes and must preserve sole ownership of its state
directory.

After relaxation, qualifying current reads monitor the cleared converted command
for ten minutes. A match with that command which contradicts current intent records
`suspected late-write violation`, cancels local work without a look, re-quarantines
the output in a new epoch, and repeats automatic recovery (§11 A9). Each cleared
command can raise at most one suspicion, on a new observed transition; the
triggering observation becomes the baseline, so unchanged reads cannot trigger
again. The window starts at the suspicion and is `max(S, min(2^k * S, 600 s))`,
with Hue S = 5 s; existing sent work still needs verified settlement plus S.
Older-epoch observations cannot clear a newer epoch. The journal retains k,
the last suspicion's wall time, epoch, consumed monitors and observation baseline.
On restart it retains these values and starts fresh conservative monotonic waits;
no previous process clock is reused. After 24 hours of monotonic quiet k resets.
Suspicions never disable relaxation. Each incident emits a bounded
`hue-suspected-late-write` log with the output's local id and k, and a bounded
journal diagnostic. Power comparison is exact; bounded Hue scalar/XY comparison
uses 0.0001
(the published conversion precision). Duration and streamed pixels are unobservable;
no origin or detection latency beyond health cadence is asserted. Diagnostic
monitoring restarts conservatively for ten minutes after a process restart.

| Uncertain command | Required observations after proof or named window | Unobservable / evidence limit |
| --- | --- | --- |
| CLIP light on/off/dimming/colour | Typed on and brightness for every allowed member, matching private owner, and each affected CT/xy field; matching epoch, binding and dispatch serial. | Acknowledgement is not delivery; state does not establish transition completion without the ordering proof. |
| Claim or release | All member control state plus selected and overlapping configuration, current verified ownership, fresh guard and continuous ordered events. | A configuration read alone cannot establish completion or event continuity. |
| Stream handoff | The same control/ownership evidence, stopped local transmission and reviewed stream completion proof. | CLIP state never confirms streamed pixels. No exact-pixel receipt is manufactured. |

The scheduler calls `adapter.reconcile()` or a current/health refresh under the
shared backoff/budgets even while stopped and offline. Reconciliation uses its
epoch, not the cancelled playback generation. It records a detached, typed,
local-indexed `adapter.observed_state`, including results different from intent;
verified XY mode can explain a null CT after an uncertain CT intent. There is
no sent-frame receipt and no automatic restart. A route change, restart, elapsed
time, health-only success or unrelated geometry/catalogue success cannot clear
an epoch. The first qualifying observation does. A stale completion cannot
clear a newer epoch or overwrite a newer write's observation.

Stop/default/off still require membership, authority, ownership and the Hue sync
guard. Except for listed-only, Stop/off cancel local output before lane/deadline
refusal of the requested look. This adapter does not implement a physical
recovery write while quarantined: it refuses until the observation procedure
above establishes reconciliation. An off/release acknowledgement never clears
quarantine. Ordinary looks do not require unrelated layout/effect-list caches.
CT and minimum brightness obey every observed member's capability bounds; an
inventory that cannot fit even its minimum REST slots is refused before writing.

Run `pump_events` on the dedicated scheduler event worker. The transport handles
chunked SSE framing, bounded headers and a rolling sixty-second heartbeat idle
timeout. Batches retain the iterator/socket; EOF, invalid ordering or transport
loss immediately cancels frames and queued
work, bumps the generation and notifies the controller without releasing another
owner. Reconnect and fresh guard reads never resume output. An explicit newly
accepted Start uses the adapter-internal `apply_colours(..., start=True)` handoff;
ordinary frame ticks cannot re-arm a cancelled run. The controller must discard
old waiters when consuming `on_cancel`. Sparse events/heartbeats never renew complete
guard freshness. SSE comments (including `: hi`), event-only frames and empty or
whitespace-only `data:` frames count as transport activity; they neither become
JSON updates nor establish ordered event health. A complete area read superseded
by an epoch change is discarded and retried once, using a new GET within the
original deadline, shared REST budget and caller fence. A second race, cancelled
command, failed read or exhausted deadline still refuses; reconnect never replays
commands. `hue-guard-lapse reason=...` WARNING diagnostics emit at most once per
reason/minute per bridge, after releasing the bridge lock, without endpoints,
payloads or exception messages. A quiet bridge ends its stream with `events-idle`
about every two minutes. That is only an INFO `hue-guard-lapse reason=events-idle
recovered` if nothing was lost: no stream or command of ours was stopped, and the
area read right after it shows every bound area known and under nobody else's
control. It has its own minute, so that it never holds back a warning:

| Reason | Meaning |
| --- | --- |
| `events-eof` | Event transport reached EOF. |
| `events-idle` | An open stream reached its idle timeout between two events, and output of ours was stopped, the area read after it failed, or an area is unknown or controlled by somebody else. A timeout before the stream is open or within an event is a `read-failed:` reason. |
| `events-stale` | Event continuity was lost without a more specific cause. |
| `events-malformed` | Nonempty invalid JSON, malformed framing or an invalid event envelope/update. |
| `events-replayed` | Duplicate/replayed event ID. |
| `area-unknown` | An event references an unobserved area that may overlap. |
| `auth` | Missing application key or authentication refusal. |
| `epoch-changed` | An area read was superseded; this can describe a race recovered by the bounded reread. |
| `fence-cancelled` | A read refused because its caller fence was cancelled, before or after the reply. |
| `read-failed:<error.word>` | Safe `AdapterError` word, e.g. `device-unreachable` (also a stream open answered with another status than 200), `sync-unknown` or `deadline-exceeded`. |
| `read-failed:<ExceptionClass>` | Non-adapter failure class; the exception value is excluded. |

CLIP light echoes correlate against at most 256 converted
commands, registered before transport entry and retained through each command's
transition plus a bounded two-second reporting allowance. Matching uses the exact
bound resource and all observed light-state fields from one still-plausible
command; only known resource identity/metadata (`id`, `type`, `id_v1`, `owner`,
`metadata`, `service_id`, `product_data`) and known capability advertisements
such as gamut/schema/effect lists are excluded. Unknown fields are treated as
state and cancel, even beside matching state. Member `mode` is checked separately
for ownership below. A supplied owner must still match
the private binding, and changed topology still cancels. Power is exact;
brightness allows 0.005 percentage points for two-decimal reports, CT allows one
integer mirek, and direct xy allows 0.0001 per coordinate. Known command companions
include `mirek_valid`, invalid/null CT after xy, inactive dynamics/effect status,
and the xy a bridge derives from CT. Derived CT xy must be within 0.002 per
coordinate of the local Planckian approximation; it is not an arbitrary colour
allowance. Other state fields and contradictory companions still cancel. A
sparse echo can match an older command while a newer look waits.
Definitely unsent/rejected candidates are
removed. This limited association cannot establish physical delivery or clear
quarantine. Fields outside the candidate, expired candidates, deletes and foreign
changes still cancel immediately. A look has an independent cancellation token;
playback generation changes alone do not invalidate its remaining members.
Guard loss, takeover and foreign changes invalidate both tokens and queued work.
The newest waiting look supersedes older waiting looks, including two on-looks
without an intervening Stop.

Member `mode: streaming` echoes require the reviewed stream's verified ownership.
During claim/release only the corresponding mode observation may be buffered,
bounded by the operation deadline, until its validated result and authoritative
ownership read. Claim association is provisional and never replaces `owns()`;
foreign ownership, authority/guard failures and contradictory light changes are
processed immediately. Actual foreign ownership cancels immediately. Ordinary
colour/on/off/metadata events and non-geometric location fields (including
`equalization_factor`) never invalidate layout geometry; topology changes
require a complete refresh. Health observations of off or changed brightness
cancel a run without restoration. Frames never send compensating REST power or
brightness writes; an observed off refuses further stream ticks. A newly accepted
explicit spatial Start may power the pinned members on under the normal guard,
request and persistence budgets, then freshly observe every member on before
streaming. It can reuse a still-verified own lease. It never requires a person to
switch the members on first, and a later frame tick cannot restore an observed
off. After cancellation, a frame without a fresh explicit Start is refused with
the internal controller signal `deadline-exceeded`; it does not resume a run.
The strip ends
may differ in height by at most 0.01 of the area height, with both ends within that
tolerance of the lower edge and ordered left to right. Each end may sit within
0.01 of the strip's x extreme in the same aspect-corrected units (area height).
The TV planner retains its
reviewed vectors with a
TODO to adopt `service/layout_overlay.py` after coordinator integration. Hue's
closed x/z geometry has no non-zero global rotation or panel `side_source` field;
contract v3 §11 adds neither to Hue. Complete-answer bounds still apply.
Production spatial streaming stays disabled without the separate reviewed
non-stealing claim and DTLS codec gates. Synthetic TLS, ordering and race fakes
are not hardware acceptance evidence.

## Ambiguity, quarantine, cancellation and locks (shared adapter rule)

This section is binding for every adapter and for the controller code that dispatches to them. It refines contract v3 §6–§7 ("quarantine, cancel, then reconcile from safe observations") without changing any wire shape. Where this section and the contract differ, the contract wins.

### 1. Classifying a write

- Classify each write using the endpoint's validated application semantics. There are five outcomes:
  - **not sent**;
  - **accepted**;
  - **definitely rejected**;
  - **known partial result**;
  - **uncertain**.
- Quarantine only an **uncertain** result where a mutation may have reached the device.
- A valid response can be bodyless (for example Nanoleaf `204 No Content`).
- None of these establish the mutation outcome on their own:
  - the HTTP status alone;
  - malformed or truncated replies;
  - generic intermediary errors.
- Evaluate multi-request batches across every dispatched component.
- A local refusal before any I/O is **not sent**, never uncertain. Examples: lane or permit busy, budget, listed-only, guard.
- A connect failure before the request was transmitted is **not sent**.
- **Warnings.** Documented non-fatal warnings preserve acknowledged acceptance. They do not prove physical delivery, nor the success of failed or unacknowledged components. A known partial result must not publish a complete successful frame.

### 2. Quarantine epoch and cancellation

- **On uncertainty:**
  - Atomically quarantine the affected logical light and invalidate its controller generation.
  - Cancel its unsent frames, retries and pending looks.
  - Fence every dispatch and completion by generation, route/binding and ownership.
  - Keep the accounting for already-sent uncertain work.
- **Owned streams.** Stop transmitting an owned stream. Release only a lease still verified as ours.
- **Never** do any of these:
  - stop another owner;
  - restore a previous effect;
  - replay the uncertain command;
  - switch transports to repeat it.
- **Scope.** Quarantine follows the affected physical outputs across routes. It does not spread to independent areas that share credentials or rate buckets. Controller-wide outages, credential revocation or overlapping ownership restrictions that were established independently keep their proper scope.
- **Epochs.** Each quarantine has an epoch identifying its affected outputs, route/binding and uncertain dispatches. A callback for an older epoch cannot clear a newer quarantine.
- **Interface.** The adapter↔controller interface reports the dispatch outcome class and cancellation explicitly. An error word alone cannot distinguish these cases.

### 3. Reconciliation

- **Clearing.** Clear an epoch atomically on its first **qualifying reconciliation observation**. Such an observation:
  - is ordered after all potentially effective old writes;
  - covers the affected observable control and ownership state;
  - has no newer uncertainty.
- Record the observed result even when it differs from the intended command. Do not manufacture a sent-frame receipt.
- Quarantine never outlives the first qualifying reconciliation observation. Unsupported evidence never becomes success merely to guarantee clearance.
- **Scheduling.** Reconciliation continues asynchronously under the shared budgets and backoff while playback is stopped and the light projects offline. It does not depend on `ready` or `running`. Reconciliation callbacks use their own epoch, not the cancelled playback generation.
- **Not reconciliation:**
  - a restart alone;
  - elapsed time alone;
  - a route change;
  - an unrelated health, layout or catalogue success.
  The only exceptions are the named procedures in "Recovery relaxation, HA correlation and playback ownership" below.
- **After clearing.** Clearing leaves playback stopped. Recovery never resumes automatically.
- **Evidence matrix.** Each adapter supplies a reviewed command-to-observation matrix, with its ordering/completion proof and its unobservable fields:

| Adapter | Required evidence, as applicable to the uncertain command |
| --- | --- |
| Hue CLIP v2 | State for all affected allowed members. For claim/release/stream operations, also the selected and overlapping entertainment configuration plus verified ownership and event continuity. CLIP state is never presented as confirmation of streamed pixels. |
| Nanoleaf | Authenticated power, brightness, colour mode and relevant colour, and the current effect. Temporary bulk display needs installed-firmware evidence that defines completion and a meaningful observation. Whole-controller state does not establish every panel's colour. |
| WLED | Power and brightness; the affected segment's control, effect and freeze state; the realtime-owner status; a valid segment/map identity. Normal state reads do not report the individual-colour `i` payload, so exact pixel reconciliation cannot be inferred from them. |
| Home Assistant | Every bound entity's availability and relevant state attributes, plus any required verified Hue guard. Integration-specific evidence must distinguish device observations from optimistic, restored or cached state. |
| LaMetric Sky via HA | The same as Home Assistant, across its reviewed binding. No direct Sky reads, stream operations or key requirements as a recovery shortcut. |

Hue claim/stream quarantine has a separate read-only proof: every quarantined
dispatch must be settled before a fresh observation starts, after
`settled_at + max(15 s release timeout, RELAXATION_WINDOW) + relaxation_backoff_window`
and the existing backoff-origin gate. The same reconcile pass must observe the
complete `entertainment_configuration` and affected light collections at one unchanged guard
epoch (a complete authoritative collection can substitute for healthy events),
with a verified `/auth/v1` application identity. The selected area is inactive
with no streamer, or active with a valid `auth_v1` streamer of a different
application; an own application, missing identity, failed read, open/provisioning
local DTLS session, obsolete binding, bad recovery or active write prevents
clearance. Light kinds in a mixed epoch independently require their existing
ordering proof or relaxation; only the whole eligible epoch clears atomically.
Claim/stream clearance records `cleared by proof` without values and re-persists
the recovery journal. A mixed epoch using light relaxation retains its relaxation
diagnostic and monitors. Reconciliation sends no remote write, flushes no deferred
look and never resumes playback. Restart custody proves the previous process
has exited and starts a fresh monotonic window; it does not prove device state.

After a restart with a rotated application key, an area still active under the
old application reads as foreign and can clear quarantine through this proof.
This accepted behaviour is safe: reconciliation sends no write, Start remains
refused with `syncing`, and playback never resumes automatically.

- **HA echoes.** HA may update state optimistically right after a command. A newer event or REST read alone is therefore not proof of a device observation, and the absence of `assumed_state` does not prove provenance.
  - Identify self-echoes through verified integration/context semantics and pending-command correlation. Equality or timestamps alone are insufficient.
  - A self-echo never triggers foreign cancellation, and its arrival alone does not reconcile physical state.
  - A proven device-derived report may qualify even when it correlates with our command.
  - Commands stay on REST; observations use the permitted filtered subscriptions and individual reads; WebSocket `call_service` stays forbidden.

### 4. Stop and off

- Except for listed-only refusals, Stop immediately cancels local owned playback and queued output, even when its requested look is refused.
- Physical default, off and release commands still require the applicable membership, authorization and ownership guards. Examples: the Hue sync guard, and external sync forbidding illumination and release writes.
- During quarantine, a recovery off/release is permitted only through an adapter-specific procedure that establishes ordering against uncertain old writes.
- A response acknowledgement alone does not clear quarantine.

### 5. Observation failures and freshness

- A local scheduling refusal is a skipped observation. It does not change successful timestamps, failure counters or a good layout's failure marker.
- An ordinary failed read never creates command ambiguity. Actual refresh failures apply to the corresponding surface only, keeping the stale-cache treatment above.
- These take effect immediately under the contract's ordered truth and cancellation rules:
  - definitive route or entity unavailability;
  - rejected authority;
  - external takeover;
  - required-guard failure.
- Only successful observations renew freshness. Health expires after 30 s, and repeated local refusals cannot extend it.
- Any transport debounce needs a separately agreed, fixed definition and must not delay those safety transitions.

### 6. Locks, permits and deadlines

- Hold cache and controller snapshot locks only for bounded snapshot or commit work.
- Network I/O and rate waits happen outside those locks. Revalidate generation, route and ownership before dispatch and before commit.
- Passive reads use committed snapshots.
- A separate transport permit may span bounded I/O, to enforce one request in flight per controller.
- Reserve observation capacity and bound non-preemptible writes, so that another area cannot starve guards or health. Where freshness cannot be kept within the shared budget, refuse dependent output with the specified safety word instead of adding concurrency or extending freshness.
- **Request deadline.** Exactly three seconds from complete request receipt, including queue and lock waits and response completion. Hue authoritative preflight gets at most two seconds in total.
  - Expiry before acceptance returns `deadline-exceeded` and fences late acceptance.
  - Accepted intent need not wait for physical completion.
- **Refresh schedule.** Layout/list at most every 300 s, health/current at most every 10 s, Hue guard at most every 1 s, each with its contract validity window and polling floor.

### 7. Error words

- Use the ordered truth precedence: listed-only, external sync and unknown guard come before ambiguity.
- Where permitted, quarantine refuses control with exactly `503 {"error":"ambiguous-command"}`.
- Passive GETs keep their specified projections and envelopes. Settings may save offline.
- House actions express ambiguity per light in `HouseAction`, keeping its aggregate success/refusal rules.
- Never introduce `busy`, never return an upstream 429 verbatim, and never use `stale` for lane contention. `stale` stays limited to operation/revision conflicts. Local budget exhaustion before acceptance uses `deadline-exceeded`.

### 8. Values, warnings and logs

- Reject invalid public types and ranges according to the contract.
- Convert valid intent into verified transport capabilities, applying the defined numeric clamping and rounding once. This includes colour-temperature bounds and brightness scaling.
- Unsupported colour functions follow the agreed conversion/refusal policy.
- Gradient count, topology, membership and sample completeness are structural constraints. Rebuild a complete valid frame through the shared evaluator, or refuse. Never truncate samples or invent destinations.
- Capability validation reduces predictable rejections but cannot guarantee that a device never answers 400.
- **Logging.** Log only bounded, predefined internal warning codes, obtained through an allowlisted mapping; an unrecognised warning maps to a fixed unknown code. Never log raw warning text, resource or entity names, identifiers, URLs or values. Record reconciliation through the existing bounded normalised models, without raw response capture.

## Recovery relaxation, HA correlation and playback ownership (rule amendment)

This amendment extends the binding shared rule above. It was settled with:
- a Codex gate (two rounds);
- an independent Fable opinion, requested under the owner's 2026-12-05 mandate.

Contract v3 §11 A7 records agreement for the **availability relaxation** in R2.
Production adapters may enable it only with its reviewed profile, allowances and
monitoring requirements. The memory reference/fake instead clears quarantine by
matching-epoch synthetic proof-based reconciliation, normally on the next
ten-second tick; it does not exercise production relaxation timing.

### R1. Late replies

- An uncertain request keeps its connection open in the background for a drain window D after the caller's 3 s deadline:
  - D = 30 s for WLED, Nanoleaf and Hue CLIP;
  - D = 60 s for HA REST.
- **Accounting.** An unresolved request keeps counting against one-request-in-flight and the shared budgets until it resolves or is aborted. Draining has a bounded resource cap: at most one draining request per controller. If draining prevents freshness, dependent output stops or refuses under the existing rules.
- **A late reply reclassifies; it does not by itself clear.** A complete, validated late reply reclassifies that dispatch using the endpoint's application semantics, independently of cancellation. It establishes an ordering barrier only where the reviewed endpoint/integration profile proves that all potentially effective old work has completed or been irrevocably discarded, including deferred downstream work and retries. Otherwise the R2 relaxation applies (when enabled).
- **Clearing** still requires all of:
  - the applicable evidence-row observation;
  - an atomic matching-epoch check;
  - no newer uncertainty.
  It publishes no cancelled frame and no fabricated physical receipt.

### R2. Availability relaxation (named; not an ordering proof)

This controller drives lights. A late old write shows a wrong colour or power state, never a safety hazard. Detecting it depends on qualifying observable evidence (see the evidence matrix's unobservable fields) and on the change surviving until it is observed (see R4). On that basis the following bounded sequence is a deliberate **availability relaxation**: the delay values are explicit operational assumptions, not firmware timing guarantees.

1. **Abortive close.** When D passes without a reply, the adapter aborts the connection:
   - `SO_LINGER` is enabled with a zero timeout when the socket is opened;
   - response and file wrappers are closed and descriptor closure is verified;
   - library retries and redirects are disabled, and there is no proxy in the path;
   - the connection is never reused.
   Tests prove these properties.
2. **Window S.** A device-class window S passes after the abortive close:
   - WLED 3 s;
   - Nanoleaf 5 s, until measured;
   - Hue bridge 5 s.
   - **HA** relaxation requires a versioned, reviewed integration profile describing admission queues, complete attempt/timeout/backoff behaviour, deferred work, downstream transport and the underlying device allowance. S includes those allowances, including the underlying device-class window unless the profile accounts for it elsewhere. Unknown or unbounded deferred delivery is ineligible; such a light stays quarantined.
3. **Observation.** A full command-specific evidence-row observation, started after the window, is required. Optimistic, restored or cached HA state does not become qualifying evidence merely because the window elapsed.
4. **Clearance.** The existing epoch, binding, ownership and atomic-clearance checks apply. Clearance is recorded as **"cleared by relaxation"**, distinct from a proof-based clearance, and it leaves playback stopped.
5. **Suspected late write.** For a diagnostic monitoring period of 10 minutes after a relaxation clearance, an observed state that qualifyingly matches the cleared uncertain command but not the current intent records a **suspected late-write violation**, without asserting its origin.
   - Current local output is cancelled without a look, and the output is re-quarantined.
   - The relaxation then runs again exactly as contract v3 §11 A9 defines. In short:
     - one suspicion per new transition, with the triggering observation as the baseline;
     - a running light ends with `last_end` foreign/none and no look;
     - a new epoch, with the window `W_k = max(S, min(2^k × S, 600 s))` starting at the suspicion;
     - k persisted across restarts and reset after 24 hours without a suspicion.
   - No suspicion disables the relaxation, and no state is permanent. Each suspicion and re-quarantine is logged as a bounded code with the output's local id and k, never raw values, so repetition shows up as a pattern for human review.
   - The monitoring period is diagnostic coverage, not an execution-lifetime bound.
6. **Restarts.**
   - A restart alone never clears ambiguity.
   - A verified device restart may replace the delay portion only under an adapter-specific reviewed barrier that accounts for every potentially effective dispatch, upstream retransmission or retry, and downstream queue. The boot must postdate every affected dispatch, with the marker's timing uncertainty included.
   - Direct transport and disabled client retries alone do not establish this barrier. The required observation follows.
7. **Crash safety.**
   - Before transmission, mark the affected output durably as having potentially effective work, or use an equivalent startup fail-closed scheme.
   - At startup, every unretired dispatch is quarantined, as is every affected output whose recovery state cannot be trusted.
   - A crash must not erase ambiguity merely because its timeout classification had not happened yet.
   - Persisted timing data never reuses a previous process's monotonic clock.
8. **Scope.** The relaxation permits only this recovery sequence. It grants:
   - no automatic resume;
   - no replay of the uncertain command;
   - no mid-run failover;
   - no bypass of current ownership guards.
   Quarantine keeps the route-specific error table and truth precedence. Every HTTP response keeps its 3 s deadline, and recovery always runs asynchronously.

### R3. Home Assistant correlation

- **Association, not attribution.** A non-null context carrying the dedicated lightycon HA user is evidence of association with our activity. An unknown context id does not by itself make an observation foreign. Exact dispatch attribution requires independently verified correlation. An empty REST reply is valid and need not supply that attribution.
- **Context handling.**
  - Context deltas on `subscribe_entities` are partial, so id, parent and user are carried forward per entity.
  - Null contexts never match.
  - Parent relationships count only with verified causal semantics.
- **Command history.** Keep a bounded history of converted dispatched commands after acceptance, covering the integration profile's reporting delay, polling cadence and transitions. Test observations against all still-plausible historical commands before declaring a contradiction. State matching alone does not establish provenance.
- **Classification.**
  - An own-associated observation without sufficient dispatch attribution is **unclassified**. It may conservatively cancel local output without a look, but it cannot reconcile by association alone.
  - A trustworthy contradiction outside all plausible commands and transitions may be classified **foreign**, including when HA reuses our context.
  - A proven self-echo never causes foreign cancellation and never alone clears quarantine.
- **Tolerances.** Numerical tolerances are provisional fixture values. Production foreign-change classification uses a reviewed integration profile covering actual colour conversion, gamut clipping, minimum brightness, quantisation, transitions and report latency.
  - Until that profile exists, a brightness or colour mismatch is unclassified, not proven foreign; conservative cancellation without a look stays permitted.
  - Power comparison is exact. A trustworthy observed off during an on-run cancels immediately under the ownership rules.
  - No compensating off is ever sent after an earlier off is discovered.
- **Buffering.** Only observations that need command correlation are buffered, bounded by the request deadline. These are processed immediately:
  - guard failure;
  - external takeover;
  - definitive unavailability;
  - rejected authority.
- **Validated replies.**
  - A validated reply for a cancelled intent stays **accepted and cancelled**. Each batch component is classified separately, and the cancelled generation's frame is never published.
  - Well-formed reply entries for entities outside the reviewed binding (groups, templates) do not by themselves create uncertainty, though parsing, bounds and semantic validation still apply. Ignoring them never authorises commanding them.
- **Guard freshness.** Ping/pong proves transport responsiveness only and never renews guard observation time. In HA mode the Hue sync guard uses approved direct Hue guard reads; without them, Start is `sync-unknown`.

### R3a. Pending contract proposal A6: `subscribe_entities`

Contract §8 and the HA paragraph above currently permit `subscribe_trigger`, which requires an admin user. Proposal A6 is pending agreement by the contract review group and is not in effect until recorded in contract v3 §11. Under A6, the WebSocket `subscribe_entities` replaces `subscribe_trigger` and is readable by a non-admin user:
- It uses an explicit, non-empty list containing only reviewed bound lights and configured guards. An omitted or empty list would select every permitted entity, so it is refused.
- The subscription acknowledgement and the complete initial snapshot are validated.
- Compressed additions, changes and removals are merged correctly.
- Every entity is filtered locally.
- Missing required entities or permissions fail closed.
- A reconnect requires a new acknowledged subscription and initial snapshot.
- The contract §9 fake requirements follow the same text.

The R3 correlation rules above apply to whichever filtered subscription is in effect.

### R4. Playback ownership

- **No re-assertion.** During a run, power and brightness (global and segment) are asserted only for the initial accepted intent or an explicitly accepted change, except for pendant without an eligible recovery profile, which uses the inherited v2 full-state scheduler described above (contract §1 and the §4 Pendant row). An observed divergence is never a reason to restore our value.
- **Response observations** establish only the fields the write preserves and the exact endpoint reports. Examples:
  - WLED `/json/state` lacks the realtime-owner info fields;
  - individual-colour writes freeze the segment themselves.
  Fields overwritten implicitly or explicitly, realtime ownership, membership and map identity need independent ownership evidence.
- **Cadence.** Ownership checks use the existing health cadence within the contract's polling floor, plus such response fields. No detection latency is promised beyond that cadence, and none for changes overwritten before observation.
- **Divergence.** On trustworthy foreign divergence, the run and queued looks are cancelled without restoration.
- **Power-on writes.** Writes that imply power-on (HA `light.turn_on`, the Nanoleaf effect write) are sent only for an accepted intent that includes "on". They are never sent to refresh a frame after an observed off.

### R5. Smaller rules

- **Skipped observation.** A locally skipped observation stays due and is retried on the next eligible scheduler tick, respecting floors, spacing, backoff and Retry-After. It changes no successful timestamp or failure counter. Reserved observation capacity keeps health from expiring mid-playback.
- **Permit wait.**
  - Wait for a transport permit outside controller and cache locks, within the original request deadline including response completion. Send only when the remaining budget covers the response timeout.
  - Cancel Stop's local work before waiting, coalesce obsolete waiters, preserve latest-look priority, and revalidate generation, route and ownership right before dispatch.
  - Expiry before dispatch is `not sent` with `deadline-exceeded`. Local contention never yields `sync-unknown`.
- **Nanoleaf default look.** A uniform static colour frame on all emitting panels, including the emitting control square, may bypass orientation confirmation. It requires verified authenticated membership and a verified temporary-display path on the installed firmware. Until then, the physical default look is refused with `unsupported`, and Stop still cancels local playback.
- **WLED JSON capacity** comes from a reviewed firmware/build profile:
  - ESP32-S2: 24576;
  - other ESP32 (classic, S3, C3, …): 32767;
  - ESP8266: 10240;
  - the HTTP body must stay below 16384 bytes.
  These are parser/request capacities, independent of LED counts and contract ceilings. An unknown required capacity refuses dependent output through the existing `unsupported` projection.
- **Hue.**
  - Event-stream loss cancels frames and queued work immediately and never auto-resumes.
  - The warning allowlist covers every field the adapter sends.
  - The strip-end height check uses a stated tolerance of 0.01 of the area bounds.

## Interface v2

This amendment makes the binding shared rule above executable at the Python
boundary. It changes no HTTP envelope, JSON key, header or MQTT topic. Adapter
workers migrate their own modules; the controller must migrate before using
these results. `MemoryAdapter` is the complete, synchronous reference, not
hardware or integration reconciliation evidence.

Every `Adapter` mutator returns **`DispatchResult`**, including refresh,
reconciliation, pairing and local snapshot commits. Expected refusals do not
raise `AdapterError` or require reading a mutable `last_dispatch` side channel.
`DispatchResult.error` excludes controller-only `stale` and `persistence-failed`.
Pure validators/models still raise `AdapterError` for their documented fixed
words; invalid `DispatchResult` combinations raise `ValueError` during internal
construction. Pure `read_frame` raises `unsupported` for pendant. Transport
failures must be classified and sanitized at the adapter boundary.

| Result field | Meaning |
| --- | --- |
| `outcome` | Exactly `not-sent`, `accepted`, `definitely-rejected`, `known-partial`, or `uncertain`. Local accepted intent/cache commits are also `accepted`; this never asserts physical receipt. |
| `error` | Fixed contract word, or null on success. A pre-send quarantine refusal is `not-sent / ambiguous-command`, under ordered truth precedence. Newly uncertain output requires `cancelled=true`, a positive `quarantine_epoch`, and exactly one of `ambiguous-command`, `syncing` or `sync-unknown`; external sync and unknown guard take precedence over ambiguity. Listed-only never sends, so it cannot produce an uncertain result. A proven acceptance fenced before publication retains `accepted / deadline-exceeded` (or `internal` for a local publication fault), cancellation and sent accounting. |
| `cancelled` | Owned generation and all unsent frames/retries/looks have been cancelled/fenced. Already-sent work stays accounted. Controller must cancel its corresponding scheduling and house ownership too. |
| `quarantine_epoch` | Current affected-output epoch, or null. May remain non-null on an accepted ordered recovery command. It does not spread to independent areas sharing credentials/budgets. |
| `components` | Ordered, value-free component classifications for the batch, including sent uncertain work and any skipped remainder. Any uncertain component makes the whole result uncertain; known partial output never publishes a complete frame. |
| `frame`, `pairing` | Detached complete frame or `PairingReply` only on error-free acceptance, otherwise null. Unwrap these explicitly; the result itself is never serialized onto the wire. |

`DispatchContext.from_receipt(received_moment, is_current)` captures the absolute
monotonic three-second HTTP deadline. Pass the same context through all queue,
permit, guard and lock waits and every component; never restart the deadline
at the adapter call. Response completion still belongs to the controller's
same deadline. Background jobs supply their own bounded absolute deadline.
The pure, bounded `is_current` checks controller generation, accepted route/
binding and ownership. Adapters also check their internal fences before every
write and before publishing a completion. Supersession uses `deadline-exceeded`,
never `stale` or `busy`. Missing contexts safely refuse `deadline-exceeded`;
there are no success-shaped protocol defaults. Mutators are abstract methods. A waiting Stop cancels local work before waiting;
looks have priority over newly queued frames. Permit waits occur outside snapshot
locks, within the original deadline. A locally skipped background observation
stays due for the next eligible tick; it never renews a success timestamp.

| Calls | Lock, admission and completion contract |
| --- | --- |
| `observe`, `snapshot`, `truth`, `capabilities`, `read_layout`, `read_effects`, `read_frame`, `effect_list_valid(at=...)`, `pairing_status` | Bounded detached snapshots; no I/O, waits, implicit refresh or route arbitration. `snapshot()` atomically returns observation, generation, quarantine scope/route/opaque binding/uncertain dispatch ordinals, and the last normalized reconciliation observation. Keep its private binding internal. List validity uses its separate 900-second success clock, including the boundary. |
| `connection_refusal(mode=...,fallback=...)`, `verified_direct` | Pure pre-commit connection decision and public direct-Sky verification query. Serialize the decision and publication with connection/binding changes; a passed decision must not gain a new refusal after durability. No private attribute probing. |
| `configure_connection(mode=...,fallback=...)` | I/O-free publication of committed preferences after the pre-commit listed-only/type/binding/support decision. Caller drains playback before a selected-route change; adapter fences local work as well. A no-op/fallback-only save retains the accepted route and valid caches. Route changes can reuse still-valid route-specific caches and never clear physical-output quarantine. |
| `clear_frame`, `cancel` | Local invalidation; `cancel` additionally fences owned unsent work and reports `cancelled=true`. Hue uses the reviewed one-shot, nonblocking local DTLS close procedure above; otherwise these calls are I/O-free. Neither sends a look, stops another owner, clears quarantine or discards sent accounting. Listed-only refuses before mutation. |
| `publish_frame(frame,context=...)` | I/O-free, fenced remap of the current complete accepted receipt's scene program, with exact shape/sample preservation, recomputed canonical hash and size validation. Cannot fabricate a receipt from partial output, an old cleared generation or reconciliation. |
| `apply_colours`, `play_effect`, `set_power`, `pairing_start`, `refresh`, `reconcile` | May perform bounded I/O; caller must release snapshot/cache locks first. Separate transport permits may span I/O. All require context; output retains listed-only and ordered truth precedence, complete validation, route/ownership/guard and budget gates. Ordinary failed reads never produce uncertain write outcomes; local skipped refreshes do not mark caches failed or renew freshness. |

`set_power(...,stop=True)` cancels local owned playback immediately before a
look or deadline refusal, except listed-only. During quarantine it returns
`not-sent / ambiguous-command / cancelled=true` (HTTP 503) unless that adapter's
reviewed ordered off/release procedure applies. Default/on looks have no bypass.
**An acknowledgement alone never clears quarantine.** The memory fixture's
optional `ordered_recovery=True` enables only a synchronous synthetic off
barrier; it provides no production permission or firmware proof.

`reconcile(epoch=...,context=...)` runs asynchronously while stopped/offline,
under shared budgets/backoff, independently of the cancelled playback
generation. `ReconciliationSnapshot` records the actual normalized result,
observation Moment and dispatch ordering bound. It qualifies only for the
current epoch, ordered after all potentially effective old writes, with full
relevant control/ownership coverage and proven device provenance. Adapters must
derive these predicates from their reviewed command-to-observation matrix;
they are not caller assertions. HA self-echoes, optimistic/restored/cache-only
state, unrelated cache successes, route changes and time do not qualify. Clear
atomically on the first qualifying observation; keep playback stopped and frame
null, including when observed state differs from intent. Old callbacks cannot
clear new epochs. Memory test flags can exercise missing evidence; its default
evidence comes only from the synchronous synthetic device state.

`AdapterSnapshot.dispatches` is a bounded, value-free post-return accounting
channel. Each `DispatchRecord` identifies its dispatch ordinal and epoch, current
classification, drain state and whether a validated late reply reclassified it.
A transport retains its permit for the R1 drain window (30 s direct, 60 s HA),
then reports resolution/abort without replay. Reclassification alone never clears
quarantine, publishes a frame or resumes playback. The synchronous memory model
has no unresolved socket by default; `queue_dispatch(...,draining=True)` models
one retained permit and `late_reply(epoch=...,ordinal=...,outcome=...)` resolves
its accounting. Production drain/abort proofs belong to the transport workers.
`cleared_by_relaxation` is reserved on dispatch and reconciliation records for
adapters that enable the A7-agreed R2 relaxation. It stays false in the memory
reference/fake, whose clearance requires matching-epoch synthetic proof.

Wire time projection (`base.public_times`) and canonical hashes use the same
nearest-even four-place timestamps. Reference Nanoleaf geometry includes each
required `side_source`; its third panel is classified as a known non-emitting
accessory. An unclassified `unknown` panel disables spatial output. Unconfirmed
non-zero orientation (including 90°/270°) gives unavailable/orientation-unconfirmed
unless the per-device direction is explicitly confirmed. The memory fixture
defaults to a synthetic verified temporary-display path. With verification
disabled, direct Nanoleaf default looks, colour frames and spatial output all
refuse `unsupported`; colour/spatial capabilities are false. Stop still cancels
locally, and off/native effects retain their ordinary safety rules.

The controller binds the real `house.House` to live views of API-owned playback,
phase and generation tables. It serializes actions per controller and house run
publication, checks every
returned result, reports failures before invalidation, and calls house start,
stop, participation and replan hooks. The house module owns run membership and
plans only; it performs no adapter mutation. `ControllerLayouts` binds the real
layout-overlay stage/composition functions to the committed library. Effective
layout changes of owned members always go through replan, preserving run, phase
and timers. Library transactions queue device intents without waiting on I/O;
the engine seam drains them after durable acceptance. The v3 library remains
the existing protocol/stand-in in this slice.

`base.HAClient` is the single HA worker protocol, retaining its exact binding,
authority, request/deadline/current-fence, states/subscription/events, echo and
epoch-reconciliation signatures. It is an injected private transport boundary;
`FakeHACore` remains a closed in-memory service fixture, not a second protocol.

| Owning branch/module | Required migration before integration |
| --- | --- |
| Hue / `hue.py` | Replace `HueDispatch`/`HueCommandError` side-channel results with `DispatchResult`; its existing `definitely-rejected` spelling already agrees. Retain component accounting, ownership/lease/stream evidence and epoch fences. Replace `deadline=None` kwargs with the original context for output/pairing/refresh; migrate `reconcile(self)` to required `reconcile(*,epoch,context)`. Bound the authoritative guard window to min(receipt deadline, guard-window-start + 2 s), never restart the three-second receipt budget. Add all snapshot/local methods, connection precheck, late-reply accounting and shared time hashing. Off/release needs the reviewed ordering procedure. |
| Nanoleaf / `nanoleaf.py` | Replace `DispatchReport` and exception-attached metadata with returned results. Replace per-call `received_at`/`deadline`/`operation` admission with the shared receipt context and preserve component/barrier evidence. Add snapshot/local methods, connection precheck, shared time hashing, side_source and epoch reconciliation. Keep validated bodyless 204 acceptance and installed-firmware bulk completion limits; default look stays unsupported until verified. |
| WLED / `wled.py` | Replace `DispatchStatus`/`WledCallError` controller metadata with returned results, preserving private segment/map/binding/write ledger and existing outcome spellings. Replace all four call-time self.clock().mono + 3 deadlines (reviewed worker revision: wled.py lines 766, 832, 1141 and 1165) with the receipt context. Existing cancel/reconcile methods must return results and reconciliation must require epoch. Add snapshot/local methods, connection precheck, shared time hashing and late-reply accounting; pixel payloads remain unobservable without evidence. |
| Direct Sky / `lametric_sky.py` | Migrated to `Adapter` v2 with returned `DispatchResult`, one original receipt across every preparation/readback component, detached epoch/dispatch snapshots, local frame/connection methods and shared time hashing. Private outcome spellings map 1:1 to the five shared outcomes. Stop cancels before deadline/quarantine refusal; pairing and refresh never clear quarantine. Reconciliation retains A7 relaxation (`ordered=false`, `cleared_by_relaxation=true`) and A9; `qualifies()` is deliberately false on that path. TLS pin/key custody, owned stream/run distinction, brightness-mode restoration, Stop/read fences, deferred callbacks and shared budgets remain adapter-owned. |
| HA/Sky / `home_assistant.py`, `lametric_sky_ha.py` | Drop branch-local base.py HAClient/DispatchResult additions in favour of this shared base. Import only base.HAClient; migrate provisional result spellings and mutable last_dispatch/exception metadata to returned DispatchResult(error=...). Propagate the original context instead of clock()+3; add snapshot/local methods, connection precheck, shared time hashing and epoch/late-reply accounting. Preserve every bound entity's provenance/guard coverage; acknowledgements/self-echoes never clear quarantine. Sky has no direct recovery shortcut. |
| Retired `v3-skyha` | Already contained by `v3-hafallback`; retire its separate integration path and request-only HAClient addition. Migrate once through the HA/Sky row above. |
| House / `house.py` | Uses only pure adapter snapshots. API-owned live playback views provide the single generation table; controller consumes planned intents and returned transport results, reports failed(intent,reason), ended or detach before invalidation, and uses replan for owned repaints. Keep detached/ended history, aggregate HouseAction rules and independent reconciliation scheduling. |
| Core / `api_v3.py` | Migrated in this change: original receipt context through I/O, explicit result/error/cancellation inspection and frame/pairing unwraps, snapshot epochs rather than ambiguity inference, pre-commit connection decision and committed publication, no Stop-acknowledgement bypass. Per-action serialization prevents late house-run overwrite; supersession returns deadline-exceeded, never stale. Definite pre-send refusal preserves prior playback. |
| V3 fake / `tests/fakes/lights_fake_v3.py` | Migrated alongside core. Refresh, guard, timer, button, colour and pairing jobs carry bounded contexts and inspect results. FixtureAdapter uses recovery rather than safe and forwards context. Runtime uses real API, house and overlay modules over memory v2 adapters; skipped observations stay due. Quarantine clears only through explicit synthetic proof-based epoch reconciliation, never fault(ambiguous=False), current cache reads or power acknowledgements. Colour/Stop outcomes are unwrapped. Sky starts direct/needs-secret, with separate QA owner-key, display-verification and optional HA-binding fixtures under A8. |

Direct Sky's optional `build_runtime_adapter(row)` takes the private runtime row's
`public` (`LightConfig`), numeric `endpoint.address`/`port`, `credential.path` and
`options`, plus the runtime's deferred `end_foreign(last_end)` callback. Supply
`options.state_directory` as an explicit existing private 0700
per-output directory; optional `reset_pin` is the owner-operated one-shot latch.
No inline key is accepted. Construction checks the inventory and endpoint,
excludes another runtime owner and durably binds the directory to that identity
before loading pin/recovery metadata. It performs no network or key-material I/O.
`close()` fences output and closes retained exchanges before releasing custody.
The runtime lane must admit this state-directory option and enrich the private row
with its foreign-end callback before activation; its initial optional-module hook alone
does not carry either. Sky has one MAC/canvas, no bridge id or entertainment area.
The direct row cannot switch to HA or enable fallback; the separate Sky HA adapter
continues to require its reviewed explicit binding. These seams do not authorize
hardware commissioning or production activation.
