# V3 loopback fake

Run `PYTHONDONTWRITEBYTECODE=1 python3 tests/fakes/lights_fake_v3.py --port 0`.
The first stdout line is `{contract_version:3,port:<bound port>}`. Bind accepts
IPv4 loopback literals only. The process refuses inherited service environments,
blocks non-loopback socket operations and name lookups, and never opens device
transports or credentials. Stop with Ctrl-C. Temporary state is fake-owned.

The seven-light inventory is pendant, area, panels, panels-listed, sky, strip,
strip-listed. Sky uses the closed in-memory HA core; the second panel and strip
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
  An oversized complete capture refuses size-limit; it is never truncated.

Faults: none, offline, unauthorized, throttle, external-sync, claim-race,
timeout-before-write, timeout-after-write, disk-before-replace,
disk-after-replace, disk-directory-fsync, layout-change, unknown-current.
None clears transport faults without restoring revoked authority or resuming
playback. Advance runs deterministic health/current observations every ten
seconds and layout/list observations every 300 seconds; GET never refreshes.
Reset clears fake runtime/capture/operation history only. Disk faults exercise
real file-fsync/replace/directory-fsync in an isolated private temporary directory
and repair the prior committed image after refusal.

This is a core composition fixture, not a complete producer or a hardware pass.
Scene Start records an accepted controller intent; it does not run an alternate
colour evaluator or claim queued colour delivery. The shared v2 engine must be
merged to drive colour frames and pendant receipts. `APIv3.take_intents()` gives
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

Run `bash scripts/test.sh`, then `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest
discover -s tests -p 'test_api_v3.py'` and the same command with
`test_lights_fake_v3.py`.
