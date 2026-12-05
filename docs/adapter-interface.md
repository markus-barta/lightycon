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
| `apply_colours(frame)` | `ColourFrame` captures internal phase, `PlaySettings`, ordered complete normalized `Sample`s and direct spatial layout revision. Samples come from the single shared curve at that phase, with the published positions and vertical still weight. Adapter validates the complete bound/membership/revision before dispatch, rechecks guards and publishes only a complete same-generation batch. No partial frame becomes observable. |
| `play_effect(id,settings)` | ID only, exact private-selector lookup in a successfully observed list no older than 900 seconds. Unknown/stale current alone does not block a fresh-list selection. Select once; no persistent effect creation. Reference result is an independent effect (`program=null`); a controller's mapped-effect batch must retain its scene ID. |
| `set_power(on,colour=...,brightness=200,transition=2)` | Captured end/default look; brightness uses 1..254 native units, translated once per transport. Default chosen colour/brightness200/two-second fade is controller-captured. No layout/list dependency. Refuse an unsafe look even when stopping local playback. |
| `read_frame()` | Exactly `{contract_version:3,light,frame}`; pendant refuses `400 unsupported`. Non-pendant frame holds `sent,samples`. Its hash is canonical `{sent without frame,samples}`. Reference calls return response-confirmed intended commands; production MQTT/stream handoff must say `handoff`, never physical receipt. |
| `pairing_start()` | `PairingReply`: immediate 200 true for already validated prerequisites or 202 false for a button job. All other outcomes follow the adapter/mode table in §8. No token, job ID or payload. |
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

For house members the engine MUST route every layout, recipe, mapping and
settings repaint through `House.replan(light, deadline=shared_deadline)` under
the controller lock, instead of advancing the generation itself. Apply accepted
settings changes and checkpoint phase with the shared evaluator before changing
tempo. Replan reads the committed effective target/layout, rechecks membership
and guards, advances generation and queues an `Intent(operation="replan")` at
the current phase. Consume it through the same evaluator/rate queues as Start;
keep the existing run, start time and timer deadline. `dispatch_ready` drops an
obsolete layout batch and invokes this hook for a still-owned member. A true
return from `replan` means replacement work was queued, never device dispatch;
`dispatch_ready` returns false for the obsolete batch. Fence old
callbacks and completions, and retain the adapter's separate physical-membership
and device-revision checks; replan grants no newly discovered output ownership.

House spatial refusals map `orientation-unconfirmed` and `invalid-layout` to
`unsupported`: these need explicit configuration/overlay repair. Absent/expired
required data stays `cache-stale`; oversize spatial data stays `size-limit`.
Native effects and end looks keep their ordinary rules without a layout.
For participation writes, hold the controller lock across final preparation,
committed-view swap and publication. Same-generation opt-outs use the initial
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
rejection and shared rate-budget tests. No fake establishes firmware or real
DTLS acceptance. Do not weaken existing guards or claim full v3 HTTP support.

Local gates:

```sh
./scripts/test.sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p 'test_adapter_interface.py'
```
