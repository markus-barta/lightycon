# V3 loopback fake

## A12 changes

Every Light row always includes boolean `capabilities.brightness`, after
`spatial`. It is false for state `listed-only`, `unsupported` or `unpaired`;
true requires non-null `connection.active`. The fake uses the same enforced
status projection as the runtime. Default looks use saved brightness on a
capable active route, and native-effect brightness-only edits write brightness
without selecting the effect again. Supplied brightness on an incapable route
returns 400 `unsupported`, including v2-shaped pendant settings when unpaired
or HA-unbound (listed-only keeps its earlier refusal).
Direct Sky models A12 brightness as pixel gain for default looks and scenes;
its display brightness and saved baseline change only through A8 off/restore.

The QA-only `colour-frame` operation keeps its pre-A12 behaviour: it begins a
fresh run, sends a fixed frame at phase zero and detaches house membership,
even when already running. It captures the current saved brightness. A12 does not change this
explicit QA operation into a scheduler tick; live cadence/phase/timer behaviour
is verified through the real runtime with injected adapters. The existing
capture operation vocabulary and reader-first rollout gates are unchanged.

Run `PYTHONDONTWRITEBYTECODE=1 python3 tests/fakes/lights_fake_v3.py --port 0`.
The first stdout line is `{contract_version:3,port:<bound port>}`. Bind accepts
IPv4 loopback literals only. The process refuses inherited service environments,
blocks non-loopback socket operations and name lookups, and never opens device
transports or credentials. Stop with Ctrl-C. Temporary state is fake-owned.

The seven-light inventory is pendant, area, panels, panels-listed, sky, strip,
strip-listed. Sky starts on direct with `direct_paired:false`, state needs-secret,
paired=false, active=null, blocked=needs-secret, pairing=owner-secret and
transport=null. Its layout is unavailable/not-paired and effects are
unsupported/not-supported. Pairing/start returns 503 needs-secret; Sky has no
pairing button. The second panel and strip
are enforced listed-only. Device references are synthetic. Initial authorities
other than Sky are validated; use unauthorized followed by pairing/start and button to exercise
button jobs. Pairing has no job ID, token, or library transaction. Buttons on
listed-only devices refuse without any mutation.
The synthetic Nanoleaf temporary-display path is verified by default, so
default/warm looks, colour frames and spatial Start are available. This is
fixture evidence only. Pendant has no reviewed HA recovery profile: HA selection
and fallback=true refuse 400 ha-unbound without changing its direct route or
lease. Its direct status remains ready with ha_bound=false and blocked=null;
if HA is the selected route, the §2 projection is unsupported, paired=false,
reachable=false, active=null and blocked=ha-unbound, subject to ordered safety
precedence.
Sky also has no HA binding by default: HA selection and fallback=true refuse
400 ha-unbound without changing the route, library revision or playback. The
QA-only owner-key-provisioned kind supplies synthetic direct authority, never a
real key. It enables the verified pixel canvas (sky-pixel-canvas, pixel:x:y
points, fidelity=canvas, tiles=null), colour and spatial output over lmsp.
Direct Sky effects remain unsupported/not-supported and effects/play refuses
400 unsupported. No physical tile or firmware acceptance is claimed.

Sky on_off=true describes approximate off: stop the synthetic stream, set manual
brightness to brightness_limit.min (otherwise brightness_range.min), and verify
the display readback. The previous display brightness and mode are retained
privately across repeated off requests and restored on Start or a default look.
sky-display-unverified makes on_off=false and off looks refuse 400 unsupported
after local cancellation. The optional ha-sky-bound fixture adds a reviewed
synthetic HA light binding/profile without selecting it or providing a direct
key. Select HA explicitly to exercise its closed in-memory core and ha: effects;
ha-unbound can then remove that binding. Neither fixture contacts a service.

All six GET and 21 POST application routes use `service/api_v3.py`. POST uses
exact Host/Origin checks, `X-Farbspiel: 1`, `Content-Type: application/json`, one
decimal Content-Length and no transfer encoding. New actions require
`X-Farbspiel-Op: 0123456789abcdef.1` with an increasing counter per lane. Versioned
presses use integer `contract_version:3`; library and house Start readers send
the observed `expect`. Replies are compact JSON/no-store/nosniff. The unchanged
`lights_fake.py` remains the independent v1.1 fake; no v2 fake is relabelled.

QA routes have the same loopback/Host/Origin/action-header boundary:

- `POST /__fake/control` accepts exactly `{action:"advance",seconds:0..86400}`,
  `{action:"fault",light:<id>,kind:<fault>}`, `{action:"button",light:<id>}`, or
  `{action:"reset"}` and returns `200 {ok:true}`. No operation header is required.
- `GET /__fake/capture` returns exactly `{events:[{light,operation,at,points}]}`.
  Operations are read/colour/effect/off/claim/release, time is monotonic seconds,
  and points are local ordinals. It never includes raw payloads, headers,
  private entity selectors, credential material, filesystem paths or exceptions.
  Read observations expire after 60 virtual seconds. Non-read control events
  remain since reset, within a 14 KiB encoded-event budget per light. Reads may
  be evicted to make room; a control that cannot fit refuses `400 size-limit`
  before dispatch. No control evidence is silently discarded. The exact wire
  shape has no dropped-counter key; each adapter's in-process `events.dropped`
  counts removed reads. The seven-light answer remains below 128 KiB.

Faults: none, offline, unauthorized, throttle, external-sync, claim-race,
timeout-before-write, timeout-after-write, disk-before-replace,
disk-after-replace, disk-directory-fsync, layout-change, unknown-current,
orientation-unconfirmed, sync-unknown, ha-unbound, layout-size-limit,
cache-stale, deadline-exceeded, active-fallback, colour-frame, library-pending,
temporary-display-unverified, owner-key-provisioned, sky-display-unverified,
ha-sky-bound.
These extra QA fault names are explicitly supported by this fixture; application
schemas and production routes are unchanged.

Transport faults add independently per light and kind. `none` clears only that
light's transport/observation faults, without restoring revoked authority or
resuming playback. A disk fault selects a global persistence-failure stage;
injections compose per light and kind, with the most recently injected active
stage selected globally. `none` on a light clears that light's disk injections,
permitting a retry once no stages remain without discarding library state.
Other lights' faults never clear those injections; reset clears them all. An idle fault
does not manufacture playback history, and only a house member still owned by
the run can become failed/ended. WLED unauthorized cannot revoke its no-auth
direct authority. `timeout-after-write` initially quarantines the one light;
the next qualifying synthetic actual-state reconciliation (normally the next
ten-second tick) addresses that epoch
and leaves playback stopped. Stop/default/off acknowledgements never clear it;
quarantined default and ordinary off return 503 ambiguous-command after local
cancellation. Health/current cache reads alone do not reconcile ambiguity.
Contract §11 A7 agrees the production R2 availability relaxation. This fake uses
synthetic proof-based clearance instead; cleared_by_relaxation remains false
and is reserved for adapters that explicitly enable that agreed relaxation.

Additional reader fixtures:

- `sync-unknown` removes the guard; Start refuses 503 sync-unknown.
- `ha-unbound` removes the synthetic HA binding; an HA Start refuses 400
  ha-unbound. `layout-size-limit` exposes unavailable/size-limit and refuses
  spatial Start with 400 layout-size-limit, house with refused/size-limit.
- `cache-stale` retains typed stale caches and refuses dependent Start with
  503 cache-stale (house refused/cache-stale). `deadline-exceeded` simulates an
  expired control request before acceptance, giving 503 deadline-exceeded; an
  A13 conditional Start whose first comparison mismatches still gives 409 stale
  (see the fault table below).
- After saving `mode:direct,fallback:true`, `active-fallback` selects the
  synthetic eligible HA route before dispatch: active=home-assistant,
  reason=direct-unavailable. It never retries an ambiguous command. Status
  `connection.fallback` always reports the saved preference; a preference-only
  write leaves an accepted run on its route.
- `colour-frame` injects one complete fixed typed CT370 command/receipt through
  the memory adapter, with ordered samples, a canonical frame hash, and
  interval=1. Pendant gets both sent colours and online lamp receipts. This
  is an explicit QA fixture, not curve evaluation or an animation scheduler.
  It preserves the selected visible program, including when rainbow is hidden;
  a hidden selection refuses rather than selecting a different program.
  Listed-only lights refuse it before any control.
- `library-pending` exposes pending=true over the last committed revision in
  status, house and target detail until none or reset; it never exposes a candidate.
- `orientation-unconfirmed` supplies an unconfirmed 45-degree direct panel
  observation: unavailable/orientation-unconfirmed, null payload/time/revision,
  spatial=false, spatial Start 400 unsupported, house refused/unsupported.
  Effects, default and off retain their ordinary rules. `none` returns
  the confirmed zero-rotation fixture. HA and auth/size failures retain priority.
- `temporary-display-unverified` removes the synthetic direct Nanoleaf
  temporary-display verification: colour=false and spatial=false; default/warm,
  colour frames and spatial Start all refuse 400 unsupported. Stop still cancels
  locally. Off and native effects remain available; on_off=true describes the
  remaining power-off capability. `none` restores the verified fixture. This
  fault does not disable HA's separate output path.

The complete additional QA-only fault set under contract §11 A5 is the following
thirteen kinds. Their combinations retain ordinary ordered truth precedence; this
table describes each kind by itself on an applicable, paired fixture. None adds
an application error word or production route.

| QA-only kind | Reader-facing projection and refusal words |
| --- | --- |
| `orientation-unconfirmed` | Direct Nanoleaf layout unavailable/orientation-unconfirmed with null time, revision and payload; spatial=false. Spatial Start: 400 unsupported; house: refused/unsupported. Effects, default and off remain available. HA layout remains unsupported/home-assistant; unpaired/not-paired and size-limit retain precedence. Any non-zero global rotation, including 90° and 270°, needs explicit per-device direction confirmation. |
| `sync-unknown` | state offline, connection blocked=sync-unknown; connection reason keeps its ordinary configured/direct-unavailable/null value. Start/effect/Stop: 503 sync-unknown; house refused/sync-unknown. |
| `ha-unbound` | On selected HA: state unsupported, paired=false, reachable=false, active=null, blocked=ha-unbound; connection reason keeps its ordinary configured/direct-unavailable/null value. Control/pairing/HA selection or fallback=true: 400 ha-unbound; house refused/ha-unbound. Direct output remains under its ordinary truth. |
| `layout-size-limit` | Layout unavailable/size-limit, null payload; spatial=false. Spatial Start: 400 layout-size-limit; house refused/size-limit. Effects and off keep ordinary rules. |
| `cache-stale` | Typed stale layout/effects; required spatial/list Start: 503 cache-stale; house refused/cache-stale. Offline-independent settings/looks retain their rules. |
| `deadline-exceeded` | Expired single-light Start/Stop/effect/pairing: 503 deadline-exceeded. An expired A13 conditional Start whose first comparison mismatches: 409 stale; with an equal tuple: 503 deadline-exceeded. Native house output returns per-member refused/device-unreachable; pure accepted scene intent need not dispatch immediately. No busy word, and no stale word except that A13 mismatch. |
| `active-fallback` | Eligible saved fallback selects active=home-assistant, connection reason=direct-unavailable, transport=ha-rest, layout unsupported/home-assistant, spatial=false. No fault-specific error; ineligible/owned direct work stays on its route and follows ordinary device-unreachable refusal. |
| `colour-frame` | A fixed CT370 complete receipt with ordered samples, hash and interval=1 on the selected visible program; pendant has up/down and online lamp receipts. Listed-only: 400 listed-only. Required invalid/orientation layout: 400 unsupported; unavailable/size-limit: 400 layout-size-limit; stale cache: 503 cache-stale; ordinary truth/dispatch guards still apply. Capture capacity: 400 size-limit. |
| `library-pending` | library_pending=true in status/house/targets over the committed revision; no fault-specific error and no candidate publication. Cleared by none or reset. |
| `temporary-display-unverified` | Direct Nanoleaf colour=false, spatial=false, on_off=true. Default/warm, colour-frame and spatial Start: 400 unsupported; house spatial target: refused/unsupported. Stop cancels locally; off and native effects retain ordinary rules. HA output is unaffected. Cleared by none or reset. |
| `owner-key-provisioned` | Sky only: validates synthetic owner authority. Direct state ready, paired=true, direct_paired=true, active=direct, blocked=null, pairing=owner-secret, transport=lmsp; layout ready/sky-pixel-canvas, colour=true, spatial=true. Effects unsupported/not-supported, effects=false, effects/play 400 unsupported. Pairing/start 200 paired=true. unauthorized revokes it to needs-secret/paired=false/active=null/blocked=needs-secret, layout unavailable/not-paired, pairing/start 503 needs-secret; none does not restore revoked authority. No button or real key. Other controllable adapters: 400 bad-request; listed-only: 400 listed-only. |
| `sky-display-unverified` | Direct Sky on_off=false; off/default/warm looks 400 unsupported after local cancellation. Colour/spatial retain their independently verified canvas support; no display write or stream release is sent by a refused off. none or reset restores display verification. Other controllable adapters: 400 bad-request; listed-only: 400 listed-only. HA output is unaffected. |
| `ha-sky-bound` | Sky only: ha_bound=true and, with usable synthetic HA authority/health, ha_available=true. Mode remains direct and without a direct key stays needs-secret. Explicit HA selection enables ready/ha-rest, layout unsupported/home-assistant, spatial=false and reviewed ha: effects. ha-unbound gives unsupported, paired=false, reachable=false, active=null, blocked=ha-unbound on selected HA, control/pairing/HA selection/fallback=true 400 ha-unbound. none/reset removes the optional binding. Other controllable adapters: 400 bad-request; listed-only: 400 listed-only. |

Both synthetic panel controllers publish the required `side_source` on every
panel: a device-reported 100-unit Canvas square, a zero-reporting Canvas square
resolved to 100 through the producer's nominal table, and a zero-reporting
classified, known non-emitting fixture accessory drawn with side 1 and
source placeholder. The nominal source is the vendor's
[OpenAPI layout table](https://nanoleaf.atlassian.net/wiki/spaces/nlapid/pages/2789310530).
The known accessory is excluded from output membership. Geometry revisions
hash these published values, including their source. No physical firmware
orientation or footprint acceptance is claimed by this synthetic fixture.

Advance runs deterministic health/current observations every ten seconds,
layout/list observations every 300 seconds, and explicit synthetic Hue guard
observations every second. All background calls carry a bounded context. A local
permit skip stays due and is retried at the next eligible tick, without changing
success timestamps or cache failure state; GET never refreshes.
Large advances coalesce unobservable intermediate ticks, retaining the final
observation of each surface, the complete 60-second read window and exact timer
boundaries. Due observations and quarantine reconciliation are never skipped.
An A13 conditional Start's final step applies the addressed light's due timer
end as the producer does and leaves its look, coloured at expiry, as an engine
intent. The fake's synthetic engine drain sends that look once, after the POST
or at the next tick if the light is busy, under the controller permit and the
generation fence, without retry; a later Start supersedes it. While such a
look is queued, advance never skips its tick.

**Limit.** Keyed Starts (`expect_playback`) are not supported concurrently with a
`/__fake/control` advance or reset: send each request only after the previous one
has answered. If they overlap, the fake runs them one after the other, in either
order. If the control action goes first, the Start is answered from the state and
clock it left, so its times and its answer (200, 409 `stale`, 503
`deadline-exceeded`, or 400 `bad-request` after a reset) can differ from an
ordinary Start's. Production is not affected: the
producer has no control actions, and a Start that meets a device end it has not
applied yet is answered as an ordinary Start; a later status can show that end
with reason `foreign` (contract §11 A13).

Reset clears fake runtime/capture/operation history only. Disk faults exercise
real file-fsync/replace/directory-fsync in an isolated private temporary directory
and repair the prior committed image after refusal.
Device actions serialize per controller (shared credential owner); house actions
acquire only eligible members in fixed controller order. Library writes take no
device permit and queue participation looks and replans for the engine seam;
the fake drains queued house looks/effect joins after each POST and every tick,
under only the relevant controller permit. A POST returns the API's commit-time
snapshot, taken after the action publishes controller/library state and before
that later synthetic engine step. Draining never replaces the response with a
new status, even when it finishes before the response is sent. For example, an
accepted participation join or target edit can return `now.sent:null`; a later
GET shows the effect receipt after dispatch. The same rule applies to nested
status envelopes. HTTP codes and JSON shapes are unchanged. Busy owners stay
queued for the next tick, so library writes do not wait behind their transports.
Scene colour intents remain available to the shared evaluator through
take_intents(); draining them
does not manufacture a colour receipt. Superseded unsent single-light presses
and adapter waiters refuse as not-sent/deadline-exceeded, with latest-look
priority. A library request
that misses admission before staging returns 500 persistence-failed with no
candidate or delayed commit.

The in-memory HA core models only `subscribe_entities` with an explicit non-empty
allowlist, including an optional verified guard. The consumer validates the
acknowledgement and complete initial snapshot, merges compressed additions,
changes and entity/attribute removals, and locally filters every entity again.
Missing entities or permission failures leave it unready; disconnect discards
its cache, and reconnect requires a fresh acknowledged subscription/snapshot.
These are synthetic in-process messages, with no public entity IDs or real WS
transport. The adapter's passive observations remain explicit QA refreshes.

This is a core composition fixture, not a complete producer or a hardware pass.
Scene Start records an accepted controller intent; it does not run an alternate
colour evaluator or claim queued colour delivery. The shared v2 engine must be
merged to drive evaluated colour frames and pendant receipts beyond the explicit
fixed QA fixture. `APIv3.take_intents()` gives
the latest unsent scene per light with generation, captured recipe/settings,
unrounded phase, route and layout revision, and removes what it returns. A
timer look left by an A13 conditional Start's final step is neither returned
nor removed; it stays for that light's own engine step. The engine rechecks generation,
route, caches and guards before dispatch and completion; consuming an intent
is not a handoff. Native effects/default/off
use the memory adapters now. The stand-in library has no production migration,
background rebase, or restart claim. House routes, status, participation and repaint planning use the real
service/house.py library, with APIv3 as the sole playback-generation owner.
TV overlays use service/layout_overlay.py for staging and effective projection;
owned layout changes replan at the current phase with the original timer. Throttle is a safe
unreachable refusal; claim-race is a non-stealing syncing refusal. They do not
prove production queue/backoff or busy-claim behavior. See the worker report for
the remaining integration and acceptance gates. Production `APIv3` does not
recognize either QA route.

Run `bash scripts/test.sh`; it discovers every `tests/test_*.py` suite, including
the v3 API and fake suites. The individual unittest discovery commands remain
available for targeted diagnosis.
