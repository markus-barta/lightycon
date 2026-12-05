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
| `set_power(on,colour=...,brightness=200,transition=2)` | Captured end/default look; brightness uses 1..254 native units, translated once per transport. Default chosen colour/brightness200/two-second fade is controller-captured. No layout/list dependency. Refuse an unsafe look even when stopping local playback. |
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
old success time and stays due under the polling floor. Disconnect and lamp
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
The production dependency profile is Paho 2.1.0 **without PySocks**. Other
versions/proxy-capable installations refuse `unsupported` pending profile
review. In the [reviewed source](https://raw.githubusercontent.com/eclipse-paho/paho.mqtt.python/v2.1.0/src/paho/mqtt/client.py),
that absence disables proxy selection before environment/default proxy lookup;
the adapter never prints or changes proxy configuration. Transport is raw TCP,
without TLS/WebSocket/file wrappers, redirects or per-command client retries.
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

In the reviewed Paho 2.1.0 source, threaded QoS-0 publication queues on success;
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
Without the profile/evidence, quarantine stays in place. A matching epoch is
retired durably before atomic clearance, marked `cleared_by_relaxation`; playback
and frame stay stopped/null even when actual state differs from intent.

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
commands. Initial accepted animation asserts on and
brightness; later frames omit state and unchanged brightness.
`colour_preserves_power=true` requires an installed-device fixture establishing
that those colour-only writes preserve power. Without that profile, continued
animation is refused. No observed divergence is repaired by reasserting output.

`apply_colours` handles a complete pre-evaluated fixed pair with a 0.3-second
cut. Native-fade integration uses `apply_step(settings, phase, programs=...)`,
which calls the original `farbspiel.step_payloads` without another curve. The
owning engine must retain `step_delay`/interval, still scheduling and explicit
generation handling. `pendant_snapshot()` supplies actual normalized complete
PendantSent plus lamps/MQTT. Internal complete batch receipts have `handoff`
confirmation; `read_frame` still refuses `unsupported`.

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

- **No re-assertion.** During a run, power and brightness (global and segment) are asserted only for the initial accepted intent or an explicitly accepted change. An observed divergence is never a reason to restore our value.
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
| `error` | Fixed contract word, or null on success. A pre-send quarantine refusal is `not-sent / ambiguous-command`; only newly uncertain output is `uncertain / ambiguous-command`. A proven acceptance fenced before publication retains `accepted / deadline-exceeded` (or `internal` for a local publication fault), cancellation and sent accounting. |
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
| `clear_frame`, `cancel` | I/O-free local invalidation; `cancel` additionally fences owned unsent work and reports `cancelled=true`. Neither sends a look, stops another owner, clears quarantine or discards sent accounting. Listed-only refuses before mutation. |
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
| HA/Sky / `home_assistant.py`, `lametric_sky_ha.py` | Drop branch-local base.py HAClient/DispatchResult additions in favour of this shared base. Import only base.HAClient; migrate provisional result spellings and mutable last_dispatch/exception metadata to returned DispatchResult(error=...). Propagate the original context instead of clock()+3; add snapshot/local methods, connection precheck, shared time hashing and epoch/late-reply accounting. Preserve every bound entity's provenance/guard coverage; acknowledgements/self-echoes never clear quarantine. Sky has no direct recovery shortcut. |
| Retired `v3-skyha` | Already contained by `v3-hafallback`; retire its separate integration path and request-only HAClient addition. Migrate once through the HA/Sky row above. |
| House / `house.py` | Uses only pure adapter snapshots. API-owned live playback views provide the single generation table; controller consumes planned intents and returned transport results, reports failed(intent,reason), ended or detach before invalidation, and uses replan for owned repaints. Keep detached/ended history, aggregate HouseAction rules and independent reconciliation scheduling. |
| Core / `api_v3.py` | Migrated in this change: original receipt context through I/O, explicit result/error/cancellation inspection and frame/pairing unwraps, snapshot epochs rather than ambiguity inference, pre-commit connection decision and committed publication, no Stop-acknowledgement bypass. Per-action serialization prevents late house-run overwrite; supersession returns deadline-exceeded, never stale. Definite pre-send refusal preserves prior playback. |
| V3 fake / `tests/fakes/lights_fake_v3.py` | Migrated alongside core. Refresh, guard, timer, button, colour and pairing jobs carry bounded contexts and inspect results. FixtureAdapter uses recovery rather than safe and forwards context. Runtime uses real API, house and overlay modules over memory v2 adapters; skipped observations stay due. Quarantine clears only through explicit synthetic proof-based epoch reconciliation, never fault(ambiguous=False), current cache reads or power acknowledgements. Colour/Stop outcomes are unwrapped. Sky starts direct/needs-secret, with separate QA owner-key, display-verification and optional HA-binding fixtures under A8. |
