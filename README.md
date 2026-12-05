# lightycon

lightycon is the light controller of the house, formerly Farbspiel. The current
service controls an upper/lower pendant pair through MQTT v5 and provides a local
web page and HTTP API. It does not discover devices or start playback on restart.
The existing Farbspiel filenames, HTTP headers, JSON keys and MQTT suffixes are
retained for compatibility.

## Run

Use Python 3.12 or newer. The controller needs `paho-mqtt` 2.x installed in its
Python environment; the tests and offline fake use the standard library only.
Node 20 or newer is needed for JavaScript syntax checks.

For a device-free local session, run from a shell without service credentials or
service environment variables:

```sh
python3 -B tests/fakes/lights_fake.py
```

The fake prints one JSON line with `farbspiel` and `control` loopback ports. Open
`http://127.0.0.1:<farbspiel-port>/`. It uses the real service handlers, validators,
controller, worker and isolated temporary state with in-memory MQTT devices.
It refuses inherited service configuration, non-loopback traffic and DNS lookups.
SIGTERM, SIGINT or stdin EOF closes its listeners and temporary state.

To run the controller, provision the credentials file and state directory below
under the service account, then run:

```sh
python3 -B service/farbspiel.py
```

The default UI is `http://127.0.0.1:8766/`. The checkout page works without a Nix
store asset; the optional 3D scene returns 404 until a checked bundle is supplied.
The page's other controls remain available. Running the controller can publish
to the configured broker; use the fake for offline development.

## Configuration

Deployment options are environment variables. Invalid settings fail startup with
a fixed diagnostic that does not echo their values. Network access beyond
loopback requires explicit configuration of the listeners, Host allow-list and
peer networks independently. Changing a listener does not widen either allow-list.

| Variable | Default | Meaning |
| --- | --- | --- |
| `FARBSPIEL_LISTEN_ADDRESSES` | `127.0.0.1` | Comma-separated unique IPv4 bind literals. No DNS or IPv6 HTTP listeners. |
| `FARBSPIEL_PORT` | `8766` | HTTP port, integer 1..65535. |
| `FARBSPIEL_ALLOWED_HOSTS` | `127.0.0.1,localhost` | Comma-separated exact HTTP authorities. A bare host permits both that host and `host:<HTTP port>`; an explicit `host:port` permits only that authority. No wildcards or URL schemes. |
| `FARBSPIEL_ALLOWED_NETWORKS` | `127.0.0.0/8,::1/128` | Comma-separated peer CIDRs; network addresses must be canonical. IPv4-mapped IPv6 peers are not implicitly trusted. |
| `FARBSPIEL_MQTT_HOST` | Unset | Explicit broker hostname or unicast IP, overriding the credentials file's `MQTT_HOST`. Unset accepts only a loopback host from that file, defaulting to `127.0.0.1`. No port or URL scheme in this value. |
| `FARBSPIEL_MQTT_PORT` | `1883` | MQTT port, integer 1..65535. |
| `FARBSPIEL_MQTT_CREDENTIALS_FILE` | `/run/credentials/farbspiel.service/mqtt` | Absolute path to a service-account-readable credential file. Never store this file in the repository. |
| `FARBSPIEL_STATE_DIRECTORY` | `/var/lib/farbspiel` | Absolute path to an existing writable state directory. The service stores `settings.json` there and never resumes playback on load. |
| `FARBSPIEL_TOPIC_UP` | `z2m/example/light/pendant-up` | Upper lamp's complete MQTT base topic, without `/set` or `/availability`. |
| `FARBSPIEL_TOPIC_DOWN` | `z2m/example/light/pendant-down` | Lower lamp's complete MQTT base topic. Must differ from the upper topic. Wildcards, control characters, empty topics and trailing slashes are refused. |
| `FARBSPIEL_DEVICE_UP`, `FARBSPIEL_DEVICE_DOWN` | Typed z2m refs derived from the corresponding topics without their first segment (the broker base prefix) | Optional JSON objects, exactly one of `{"ieee":"0x0200000000000001"}`, `{"mac":"02:00:00:00:00:01"}`, or `{"z2m":"example/pendant-up"}`. A topic without `/` is used as-is; configure refs explicitly for other topic layouts. Configure known IEEE refs explicitly; the two refs must differ and stay ordered upper/lower. Real deployment refs belong only in runtime configuration. |
| `FARBSPIEL_PAGE_FILE` | Checkout's `service/farbspiel-page.html` | Optional immutable page path, exactly `/nix/store/<32 lowercase alphanumeric characters>-farbspiel-page.html`. Existing strict path and single-inline-script/CSP checks apply. |
| `FARBSPIEL_SCENE_FILE` | Unset; `/scene.js` returns 404 | Optional checked self-contained scene bundle, exactly `/nix/store/<32 lowercase alphanumeric characters>-farbspiel-scene.js`, at most 4 MiB. Never serve the unbundled source as this asset. |

The credentials file accepts `MQTT_USER`, `MQTT_PASS` and optional `MQTT_HOST`
assignments. Shell-style quoting and comments are parsed as data; commands and
variable substitutions are never executed. User and password must be nonempty.
Deliver credentials through the deployment's protected credential mechanism;
never log, commit or put them in command arguments. The MQTT connection uses the
existing plaintext transport; keep it within the deployment's trusted boundary.

Lamp topics retain the existing protocol: publish `<base>/set`, subscribe to
`<base>/set/#` and `<base>/availability`, QoS 0, non-retained commands and required
MQTT v5 noLocal subscriptions. The service must not share the two configured
topics. There is no discovery or automatic topic rewriting.

The fake accepts `--contract 2` (default) or `--contract 1.1`,
`--bind` (default `127.0.0.1`, IPv4 loopback only),
`--farbspiel-port` and `--control-port` (both default `0`, choosing free ports;
explicit values 0..65535). Its control listener exposes `GET /state`, `GET /calls`
and `POST /control` with JSON. A control body selects `service: "farbspiel"`,
optional `state` (`settings`, `mqtt`, `running`, `lamps`), optional `queue` and
boolean `clear_calls`/`clear_queue`. Outcomes are `mqtt_disconnected`,
`foreign_end`, `timer_end`, `stale`, `internal_error`, `slow_reply` and
`connection_refused`; only the last two accept `seconds` in `(0,30]`. Contract 2
also accepts `file_fsync_failed`, `replace_failed` and `directory_fsync_failed`: a
one-shot failure at the real snapshot store, followed by its normal repair path.
Scene/favourite request text is redacted in captures. Contract 1.1 keeps its
frozen routes and outcomes.
For example, `{"service":"farbspiel","queue":["mqtt_disconnected"]}` disconnects
the next controller-bound request. The control listener refuses browser Origins.
The service listener additionally accepts explicit documentation-only fixture
hosts and maps them to its selected port; it keeps the real same-origin checks.

## Test

```sh
./scripts/test.sh
```

The script runs the controller, fake, adapter and library suites and checks the page's inline JavaScript and scene
module with Node. The suites can also run individually from the repository root:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p 'test_farbspiel.py'
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p 'test_lights_fake.py'
```

Tests use placeholder hosts and in-memory devices. Real HTTP checks bind only to
loopback. Locally they may skip on a sandbox's EPERM/EACCES; CI requires these
checks. `FARBSPIEL_REQUIRE_LOOPBACK=1` requires the controller suite's socket check;
`LIGHTS_FAKE_REQUIRE_LOOPBACK=1` requires the fake suite's socket checks. Scope the
former to its test command because the fake deliberately refuses inherited
`FARBSPIEL_*` variables.

The optional 3D module imports `three`; packaging must resolve it into one
self-contained module and run `service/farbspiel-bundle-check.py` against
`bundle.js` and esbuild's `meta.json` before supplying the store path. This
repository bootstrap does not download dependencies or produce that bundle.

## Contract and deployment

The service and default fake implement the library and playback portions of
[the agreed v2 contract](docs/contract-v2.md): moving/still recipes with
positioned stops; softness, loop/pingpong and direction; one shared engine;
and the exact v2 status shape with `contract_version:2`, one pendant and
consistent playback aliases. The German page validates that shape before
enabling controls. Live shows the last complete sent pair; idle preview shows
the ideal recipe rather than physical lamp readback. The mixed-colour profile
`xy-srgb-d65-v1` is an approximation.

V2 settings require `contract_version:2` and accept round 2..3600 seconds,
brightness 1..100, offset 0..359 degrees and duration 0..1440 minutes.
Unversioned settings retain v1.1 input keys/ranges. A scene selection applies
its transition/plays/direction defaults for omitted fields; round and brightness
change only when supplied. Both request formats execute the v2 engine. The
[wire diff manifest](docs/goldens-v2-diff.md) records intentional changes to
stepped lower offsets, rounded positions and fade targets.

The library supports up to 32 own scenes, full scene replacement/deletion,
built-in overrides, reset, hide and restore, and six editable favourites with a
chosen slot. Status exposes effective visible and hidden entries, edited markers,
`library_revision` and `library_pending`. All nine library routes use
`contract_version:2`, the shared library operation lane and optional `expect`
revision; the page always supplies `expect`. Create returns 201 `{id,status}`;
other writes return 200 status only after file fsync, atomic replace and directory
fsync. Pending candidates remain private. A failed durable save returns fixed
`persistence_failed`, discards its in-memory effects and repairs a possibly
replaced disk image before accepting further library commits.

The German page includes an own-scene editor, built-in edit/reset/hide/restore,
and favourites with a separate choice button. After a confirmed write from this
page, unchanged editor data advance to that revision without losing unsaved
edits; the saved scene itself refreshes from the reply. Hiding or restoring a
scene also preserves its unsaved edits. Changes from elsewhere keep the drafts
locked until explicitly reconciled and replace the saved notice with a lock
message. Colour-temperature inputs show whole Kelvin and round-trip every
supported integer CT value by rounding the reciprocal in both directions.
An uncertain reply disables further library writes until the user checks and
explicitly adopts the refreshed state; the page never repeats a write
automatically. Creating/editing/choosing does not start playback or turn lamps on.
“Licht an” sends `POST /api/stop` with v2 `look:default` and applies the chosen
favourite at brightness 200 over two seconds. The initial Warm choice is 370
mired. Timer, Stop and shutdown capture that colour once for their intent,
including repeats/reconnect retries. The foreign bare-ON correction stays 427
mired without a brightness override.

`--contract 1.1` uses the frozen baseline service/page under
`tests/fakes/v1_1/`, imported through the same fail-closed fake boundary.
Production never imports that snapshot or selects a legacy engine. Keep this
pin while readers support both versions; it is test evidence, not a second
maintained production implementation.

State saves use the v2 envelope. Valid unversioned settings import without
starting playback or writing on load; the first migration save preserves a
private, create-only `settings-v1.json` backup. Unknown/corrupt formats and v2
snapshots failing full library/settings validation fall back to safe defaults
without an automatic rewrite. Settings/play acknowledgments retain in-memory
semantics; a failed background save does not undo an accepted press.
Busy background writers retry after 50 ms. Failed background saves and repairs
back off for 1, 2, 4 seconds up to 60 seconds, logging once per failure streak
and once on recovery. Playback deadlines remain independent of this backoff;
shutdown can make a final save attempt within its remaining drain budget.
Contract changes still go through the agreed review and rollout gates. Producer
v2 requires two consecutive dual-reader releases and the contract review group’s
readiness signal; local integration does not authorize rollout.

Deployment is owned by nixcfg through an immutable pinned lightycon input.
That module supplies deployment-specific network options, lamp topics,
credentials, state-directory provisioning and packaged assets. Update and review
the pin there through its normal controls; preserve the previous source pin and
compatible state for rollback. No deployment configuration or household topology
belongs here. Bootstrap does not change release versions, historical metadata
or deployment pins; calendar-version adoption needs its own approved migration.

The v3 HA adapter's private binding review includes the providing integration,
an exact [recovery profile](docs/ha-integration-profiles.json), a dedicated
non-admin lightycon HA user, and an operator-provisioned recovery journal.
`reviewed_profile("hue" | "nanoleaf" | "wled")` loads the shipped profiles
for core 2026.11.3. Missing profile, dedicated user or reviewed entity binding
means `ha-unbound`. Optional Sky-through-HA support needs an actual bound light
entity and its providing integration's profile. HA core `lametric` has no light
platform; this adapter does not establish Sky support in an installation.
There is no shipped `lametric` or pendant `mqtt` profile.
`LaMetricSkyHAAdapter` serves only an explicitly selected HA route, including
reviewed fallback; construction for the Sky's initial direct route is refused.
The direct Sky adapter owns that route and its device key under A8. HA pairing
follows §8: `ha-unbound` without a complete binding, `needs-secret` for missing
or rejected HA authority, and `device-unreachable` for failed passive validation.
It requires no direct Sky key and never starts a token-creation job.

These are named availability assumptions under A7, not ordering proofs or
commissioning evidence. S is twice the complete admission, attempt, backoff,
deferred-work and device allowance, rounded up to ten seconds without a cap.
S uses the maximum actual transition recorded among the epoch's pending command
bodies (zero when absent), plus a named 60-second scheduling allowance. With no
transition, S is Hue 15,420 s, Nanoleaf 520 s and WLED 300 s. With a two-second
look it is 15,420 s, 530 s and 310 s respectively. Values above 300 s need
commissioning review and are used in full. Hue has no HA fetch margin. For
Nanoleaf and WLED, after verified socket closure plus S, an authenticated GET
supplies the HA HTTP Date anchor A. Individual evidence reads follow after
A+1+F, with F of 80 s and 10 s respectively; each reply retains its own Date.
Nanoleaf also requires each entity's
`last_reported >= A+1+F`; `last_updated` is never a substitute. Provenance comes
from the profile's classified state paths, never HA context.

Hue requires a complete direct CLIP v2 light-state read of the bound bridge
resources, started after close + S. The approved direct Hue read-only provider
used for the sync guard supplies `read_light_state(epoch, binding, profile,
after, deadline, is_current)` as keyword arguments and returns private typed
`HADeviceEvidence`, with explicit resource-to-bound-entity mapping and actual
read start/end moments. It owns direct pairing, membership, budgets and fences;
an absent light-state provider leaves the HA route unbound; a temporarily
unpaired provider retains quarantine until it can supply the read. HA state, subscription
continuity and Zigbee availability cannot replace that read. There is no HA
clock anchor or F for Hue. Missing bridge pairing already refuses Start with
`sync-unknown`; unresolved uncertain writes retain quarantine. The shared ordered
truth table keeps `sync-unknown` ahead of `ambiguous-command` when both apply.

WLED uses the explicit assumption that continuously available, event-maintained
state reflects the device after its delivery margin. HA schedules a full device
read and resumes polling on every upstream WLED websocket loss, including short
gaps. Its filtered subscription must remain continuous throughout the window and observation;
a fresh timestamp alone cannot certify a cached metadata update or resync.
After startup or a stream gap, a fresh available initial snapshot starts a
new full S, conservatively later than the socket-close boundary. Startup is
the bound for old sockets under a single-instance assumption, never immediate
clearance. Every entity needs complete power, applicable brightness, active
colour mode/value and effect evidence, with no assumed or restored state.
Hue still needs its independent direct ownership guard. A bounded local event
drain overflow resets continuity without classifying a correlated own run as
foreign; pending attributes coalesce per entity, while off, unavailable and
unsafe guard observations take effect immediately. The ten-minute
suspected-late-write detector uses the same evidence rules. Each new matching
transition re-quarantines once, consumes the matching cleared command, and
becomes the baseline. Recovery repeats automatically from that suspicion after
`max(S, min(2^k * S, 600 seconds))`; S is never shortened. The counter resets
after 24 hours without suspicion. Schema-2 journals persist the epoch, counter,
last suspicion, normal window and at most 32 value-free incident records.
Validated schema-1 journals migrate atomically; an old disabled journal becomes
a recoverable suspicion epoch. Failed migrations stay closed. Restart retains
the counter and starts a fresh monotonic window, conservatively counting restart
as the last suspicion. Recovery leaves playback stopped and sends no replay,
restoration look or failover command. A controller maps a running output's
foreign callback to `last_end` with reason `foreign` and look `none`; idle
outputs keep their existing end record.

An unresolved HA drain retains the shared transport permit for up to the
3-second caller deadline plus 60 seconds; other HA health reads may be skipped
during that interval. Abort wakes the request thread through raw TCP read
shutdown; that thread releases response wrappers and closes with abortive
linger. Every HTTP socket starts with abortive linger for crash safety; a fully
consumed normal exchange disables linger immediately before its final close. TLS readiness waits occur outside OpenSSL, so cancellation emits no
TLS alert before the reset. Recovery requires verified socket closure and no
remaining response file references. Construction wires the approved guard provider's direct light-state read before
binding or fallback selection. HTTP mode selection remains controller work.
All adapter mutators return interface-v2 `DispatchResult` values and require the
original receipt context for I/O. Snapshots expose bounded dispatch accounting
and normalized reconciliation evidence; late replies never publish a frame or
clear quarantine. The HA-only adapter refuses a direct-route handoff; that route
belongs to the separate direct adapter.

Licensed under [GNU AGPL version 3](LICENSE).
