# V3 loopback fake

Run `PYTHONDONTWRITEBYTECODE=1 python3 tests/fakes/lights_fake_v3.py --port 0`.
The first stdout line is `{contract_version:3,port:<bound port>}`. Bind accepts
IPv4 loopback literals only. The process refuses inherited service environments,
blocks non-loopback socket operations and name lookups, and never opens device
transports or credentials. Stop with Ctrl-C. Temporary state is fake-owned.

The seven-light inventory is pendant, area, panels, panels-listed, sky, strip,
strip-listed. Sky uses the closed in-memory HA core with `direct_paired:false`;
the second panel and strip
are enforced listed-only. Device references are synthetic. Initial authorities
are validated; use unauthorized followed by pairing/start and button to exercise
button jobs. Pairing has no job ID, token, or library transaction. Buttons on
listed-only devices refuse without any mutation.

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
  Capture is a rolling ring of the most recent 60 virtual seconds, with a
  14 KiB encoded-event budget per light (including same-instant bursts).
  Oldest events leave first. The exact wire shape has no dropped-counter key;
  each adapter's in-process `events.dropped` counts removed events. Assertions
  about older activity must collect capture before advancing out of the window.
  The seven-light answer stays below 128 KiB after arbitrarily long runs.

Faults: none, offline, unauthorized, throttle, external-sync, claim-race,
timeout-before-write, timeout-after-write, disk-before-replace,
disk-after-replace, disk-directory-fsync, layout-change, unknown-current,
orientation-unconfirmed, sync-unknown, ha-unbound, layout-size-limit,
cache-stale, deadline-exceeded, active-fallback, colour-frame, library-pending.
These extra QA fault names are explicitly supported by this fixture; application
schemas and production routes are unchanged.

Transport faults add independently per light and kind. `none` clears only that
light's transport/observation faults, without restoring revoked authority or
resuming playback. A disk fault selects a global persistence-failure stage;
other lights' faults and `none` never clear it. Reset clears it. An idle fault
does not manufacture playback history, and only a house member still owned by
the run can become failed/ended. WLED unauthorized cannot revoke its no-auth
direct authority. `timeout-after-write` initially quarantines the one light;
the first successful actual-state observation reconciles it, and confirmed
Stop/default/off can clear it. Health pings alone do not reconcile ambiguity.

Additional reader fixtures:

- `sync-unknown` removes the guard; Start refuses 503 sync-unknown.
- `ha-unbound` removes the synthetic HA binding; an HA Start refuses 400
  ha-unbound. `layout-size-limit` exposes unavailable/size-limit and refuses
  spatial Start with 400 layout-size-limit, house with refused/size-limit.
- `cache-stale` retains typed stale caches and refuses dependent Start with
  503 cache-stale (house refused/cache-stale). `deadline-exceeded` simulates an
  expired control request before acceptance, giving 503 deadline-exceeded.
- After saving `mode:direct,fallback:true`, `active-fallback` selects the
  synthetic eligible HA route before dispatch: active=home-assistant,
  reason=direct-unavailable. It never retries an ambiguous command. Status
  `connection.fallback` always reports the saved preference; a preference-only
  write leaves an accepted run on its route.
- `colour-frame` injects one complete fixed typed CT370 command/receipt through
  the memory adapter, with ordered samples, a canonical frame hash, and
  interval=1. Pendant gets both sent colours and online lamp receipts. This
  is an explicit QA fixture, not curve evaluation or an animation scheduler.
  Listed-only lights refuse it before any control.
- `library-pending` exposes pending=true over the last committed revision in
  status, house and target detail until reset; it never exposes a candidate.
- `orientation-unconfirmed` supplies an unconfirmed 45-degree direct panel
  observation: unavailable/orientation-unconfirmed, null payload/time/revision,
  spatial=false, spatial Start 400 unsupported, house refused/unsupported.
  Effects and safe power operations retain their ordinary rules. `none` returns
  the confirmed zero-rotation fixture. HA and auth/size failures retain priority.

Both synthetic panel controllers publish the required `side_source` on every
panel: a device-reported 100-unit Canvas square, a zero-reporting Canvas square
resolved to 100 through the producer's nominal table, and a zero-reporting
unclassified, explicitly non-emitting fixture accessory drawn with side 1 and
source placeholder. The nominal source is the vendor's
[OpenAPI layout table](https://nanoleaf.atlassian.net/wiki/spaces/nlapid/pages/2789310530).
The unknown accessory is excluded from output membership. Geometry revisions
hash these published values, including their source. No physical firmware
orientation or footprint acceptance is claimed by this synthetic fixture.

Advance runs deterministic health/current observations every ten
seconds and layout/list observations every 300 seconds; GET never refreshes.
Reset clears fake runtime/capture/operation history only. Disk faults exercise
real file-fsync/replace/directory-fsync in an isolated private temporary directory
and repair the prior committed image after refusal.

This is a core composition fixture, not a complete producer or a hardware pass.
Scene Start records an accepted controller intent; it does not run an alternate
colour evaluator or claim queued colour delivery. The shared v2 engine must be
merged to drive evaluated colour frames and pendant receipts beyond the explicit
fixed QA fixture. `APIv3.take_intents()` gives
the latest unsent scene per light with generation, captured recipe/settings,
unrounded phase, route and layout revision. The engine rechecks generation,
route, caches and guards before dispatch and completion; consuming an intent
is not a handoff. Native effects/default/off
use the memory adapters now. The stand-in library has no production migration,
background rebase, or restart claim. Fake house/overlay seams are deterministic
fixtures pending the owned house/layout module integration. Throttle is a safe
unreachable refusal; claim-race is a non-stealing syncing refusal. They do not
prove production queue/backoff or busy-claim behavior. See the worker report for
the remaining integration and acceptance gates. Production `APIv3` does not
recognize either QA route.

Run `bash scripts/test.sh`; it discovers every `tests/test_*.py` suite, including
the v3 API and fake suites. The individual unittest discovery commands remain
available for targeted diagnosis.
