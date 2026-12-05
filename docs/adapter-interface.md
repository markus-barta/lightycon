# V3 adapter interface

This skeleton implements the shared Python boundary for the binding
[v3 contract](contract-v3.md), inheriting the [v2 curve](contract-v2.md).
It neither enables v3 on the existing service nor establishes hardware support.
Only the standard library is used. Importing these modules performs no I/O.

## Ownership

| Worker | Owned implementation files | Additional required evidence |
| --- | --- | --- |
| Hue | `service/adapters/hue.py` | CLIP local indices, explicit membership/backbone, filtered ownership events, authoritative guard, non-stealing busy/claim-race proof, reviewed DTLS codec. |
| Nanoleaf | `service/adapters/nanoleaf.py` | Authenticated rotated panel layout/control square and installed-firmware temporary static bulk fixture; no persistent effect writes. |
| Sky | `service/adapters/lametric_sky_ha.py` | Initial HA route without a direct key; optional direct requires verified lighting-widget/canvas/ownership fixtures. Physical tiles/on-off stay disabled without evidence. |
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
| `refresh(surface)` | Scheduler-only bounded health/layout/effect-list/current refresh. Schedule asynchronously in production under shared budgets. A passive reader never initiates refresh. Completion callbacks must check route/generation/ownership. Only successful observations renew the corresponding cache. |
| `truth()` | Pure ordered §2 projection through `connection_truth`; no implicit route switch. Authorization is for the selected route, otherwise configured mode; `direct_paired` is independent. Configured WLED direct is authorized even offline. |
| `capabilities()` | Function ceilings reduced by verified firmware, ownership, route, cache bounds and listed-only policy through `Support`/`capabilities`. HA has no spatial output; offline support is distinct from dispatch eligibility. Production Hue spatial needs the claim proof; optional Sky direct starts disabled. |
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
and locally filter every event; production uses verified subscribe_trigger,
never unfiltered events or WS service calls. Missing effect support, supported
empty intersection, disagreement and known none remain distinct. Response
acceptance does not fabricate a state event. Private entities never enter public
layout/frame/effect/status shapes.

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

Run the reusable `AdapterConformance` mixin in `tests/test_adapter_interface.py`
against each worker's injected transport/clock fixture. Current parameterization
covers all five adapters in direct and HA modes. Additionally each worker must
ship its ownership-table fixtures above, fake fault/cancellation/deadline races,
exact transformed layouts/effect IDs/scopes, complete frame bounds before
dispatch, capture redaction, zero listed-only mutations, generation/partial-batch
rejection and shared rate-budget tests. No fake establishes firmware or real
DTLS acceptance. Do not weaken existing guards or claim full v3 HTTP support.

Local gates:

```sh
./scripts/test.sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p 'test_adapter_interface.py'
```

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
  - a restart;
  - elapsed time;
  - a route change;
  - an unrelated health, layout or catalogue success.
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

## Interface v2

This amendment makes the binding shared rule above executable at the Python
boundary. It changes no HTTP envelope, JSON key, header or MQTT topic. Adapter
workers migrate their own modules; the controller must migrate before using
these results. `MemoryAdapter` is the complete, synchronous reference, not
hardware or integration reconciliation evidence.

Every `Adapter` mutator returns **`DispatchResult`**, including refresh,
reconciliation, pairing and local snapshot commits. Expected refusals do not
raise `AdapterError` or require reading a mutable `last_dispatch` side channel.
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
there are no success-shaped protocol defaults. Mutators are abstract methods.

| Calls | Lock, admission and completion contract |
| --- | --- |
| `observe`, `snapshot`, `truth`, `capabilities`, `read_layout`, `read_effects`, `read_frame`, `effect_list_valid(at=...)`, `pairing_status` | Bounded detached snapshots; no I/O, waits, implicit refresh or route arbitration. `snapshot()` atomically returns observation, generation, quarantine scope/route/opaque binding/uncertain dispatch ordinals, and the last normalized reconciliation observation. Keep its private binding internal. List validity uses its separate 900-second success clock, including the boundary. |
| `configure_connection(mode=...,fallback=...)` | I/O-free publication of committed preferences, with listed-only/type/binding/support checks. Caller drains playback before a selected-route change; adapter fences local work as well. A no-op/fallback-only save retains the accepted route and valid caches. Route changes can reuse still-valid route-specific caches and never clear physical-output quarantine. |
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

`base.HAClient` is the single HA worker protocol, retaining its exact binding,
authority, request/deadline/current-fence, states/subscription/events, echo and
epoch-reconciliation signatures. It is an injected private transport boundary;
`FakeHACore` remains a closed in-memory service fixture, not a second protocol.

| Owning branch/module | Required migration before integration |
| --- | --- |
| Hue / `hue.py` | Replace `HueDispatch`/`HueCommandError` side-channel results with `DispatchResult`; map `rejected`/`partial` to `definitely-rejected`/`known-partial`, retain component accounting, ownership/lease/stream evidence and epoch fences. Accept `context` for output/pairing/refresh/reconcile; add the snapshot/local methods above. Permit recovery off/release only through the reviewed ordering procedure, never clear from its acknowledgement. |
| Nanoleaf / `nanoleaf.py` | Replace `DispatchReport` and exception-attached metadata with returned results. Replace per-call `received_at`/`deadline`/`operation` admission with the shared receipt context and preserve component/barrier evidence. Add snapshot/local methods and epoch-addressed reconciliation. Keep validated bodyless 204 acceptance and installed-firmware bulk completion limits. |
| WLED / `wled.py` | Replace `DispatchStatus`/`WledCallError` controller metadata with returned results; retain private segment/map/binding/write ledger and the shared outcome spellings. Add receipt context and snapshot/local methods; make reconciliation epoch-addressed, keeping pixel payloads unobservable without evidence and refusing ownership takeover. |
| HA/Sky / `home_assistant.py`, `lametric_sky_ha.py` | Import only `base.HAClient`; migrate the provisional result spellings and mutable `last_dispatch`/exception metadata to returned `DispatchResult(error=...)`. Propagate the original context instead of starting `clock()+3`; add snapshot/local methods and epoch reconciliation. Preserve every bound entity's provenance/guard coverage; acknowledgements/self-echoes never clear quarantine. Sky inherits the HA migration with no direct recovery shortcut. |
| House / `house.py` | Consume each returned outcome/error/cancellation explicitly; preserve aggregate `HouseAction` wire rules and detached/ended history. Cancel still-owned members on uncertainty/partial output as appropriate, retain sent accounting, and schedule reconciliation independently of run state. Never treat a null frame or error word alone as evidence of acceptance or uncertainty. |
| Core / `api_v3.py` | Construct one context at complete receipt; drop locks for I/O, recheck fences before commit/response, inspect result fields, and unwrap `.frame`/`.pairing`. Use snapshot epochs instead of inferring dispatch uncertainty from `observe().ambiguous`; handle cancellation explicitly. Migrate frame clear/publish, list validity and committed connection calls; remove the Stop acknowledgement quarantine bypass. Leave prior accepted playback intact on definite pre-send refusal. |
