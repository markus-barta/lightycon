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

The v3 Nanoleaf adapter is an injected integration boundary, separate from the
running v2 service. Writes require a durable recovery journal and a reviewed
recoverable transport. `SocketHTTPTransport` uses one fresh direct socket per
request, with zero-timeout `SO_LINGER` set before connect, no retries, redirects,
proxy or connection reuse. A complete validated reply disables linger immediately
before the request thread closes, producing a graceful FIN. Uncertain writes,
malformed replies, timeouts, connect/send failures and aborts retain zero linger.
Aborting shuts down the socket's read direction and waits up to one second
outside the socket mutex for the request thread to close
with zero-timeout linger still enabled. Keeping the descriptor open until that
thread finishes also wakes a receive started just after shutdown. If the bound
expires, the aborting thread closes instead and records the fallback in its
closure evidence. A request thread aborting itself closes directly; repeated
aborts leave the descriptor closed. Its bounded parser accepts Content-Length
framing and bodyless 204 replies; other framing fails closed. `RecoveryJournal` fsyncs both
the potentially effective dispatch marker and its directory before transmission.
Keep its path private, separate per reviewed physical output binding, and retain
it across restarts. `RecoveryJournal` holds an exclusive nonblocking OS lock on
a stable `.lock` sidecar for the process lifetime, including adapter replacement;
overlapping processes cannot open the same journal. Use one journal owner per
physical binding. In-process adapter reconstruction must reuse the existing
`RecoveryJournal` instance; constructing another instance for the same path is
also refused. Never remove/replace the sidecar while an owner is alive.
A corrupt journal or unretired work starts quarantined. An acknowledged write
retires its marker in memory; the next pre-send save, `tick()` after three idle
seconds without a retirement, or `close()`
durably replaces the disk marker (file and directory fsync). Quiesce controls,
call `close()` before clean exit, then let the process exit to release its lock.
Retirement failure blocks output and preserves the previous crash marker.
`tick()` catches journal-save failures after quarantining, so the scheduler
continues safely. A storage-only quarantine clears on the next successful save
only when no potentially effective request remains; uncertain output still
requires the complete epoch recovery procedure.
A crash before retirement is durable may conservatively quarantine an
acknowledged write. A completed idle flush or clean close prevents its revival
as pending work or a diagnostic target on restart.

The externally scheduled `tick()` must run at least once per second, including
while stopped or offline. A skipped poll stays due, and due health observations
reserve lane capacity. A caller finishes within its original three-second
budget; an unresolved write retains the lane for a further 30-second drain.
Writes need at least the reviewed `MIN_RESPONSE_ALLOWANCE` of 1.0 seconds left
before transmission, including time spent waiting and saving the journal;
otherwise they refuse `deadline-exceeded` with a `not-sent` dispatch. Off can
take a free lane even if a scheduler poll is overdue; health still expires at
30 seconds, with the normal route refusal. Scheduler cadence remains required.
Late validated replies retire known outcomes and update dispatch accounting
without publishing a cancelled frame; a verified graceful close is sufficient
for a fully acknowledged or definitely rejected request. For unresolved work,
without a reviewed completion barrier, A7 permits recovery only after a
verified abortive close, five seconds, and a complete command-specific evidence
observation. Private recovery records label this **cleared by relaxation**;
playback stays stopped. Bulk display also needs an installed-firmware provider
that observes every reviewed panel. State/current-effect reads cannot supply
pixel evidence. Under that reviewed zero-linger profile, exiting the old process
closes its sockets abortively. On a new process, restored work starts the full
window from adapter startup, then needs the same full observation before it
clears. The private journal records process identity; same-process reconstruction
cannot claim this closure for still-open work. Legacy journals from before this
process marker are recovered conservatively at upgrade startup under exclusive
binding ownership. No previous process's monotonic clock is reused. Keep the
journal; normal restart recovery needs no manual journal removal.

For ten minutes after a relaxation clearance, complete diagnostic observations
can identify a suspected late write: a new observed transition matches an old
uncertain command while the current intent demonstrably differs. The monitor
uses its own five-second schedule, so staggered health/current polls
cannot starve its observations. Diagnostic reads also renew routine poll starts.
Each cleared command can trigger once, and the observation becomes the new
baseline. A running light ends with `last_end` foreign/none and no look. A new epoch waits
`max(5, min(2^k * 5, 600))` seconds from the suspicion, then requires full evidence
again. Recovery stays enabled and playback stays stopped until a new Start.
The journal preserves k, last-suspicion time, epoch, consumed commands and bounded
diagnostic records; k resets after 24 hours without suspicion. Restarts use a
fresh monotonic origin, conservatively restarting the window. An uncertain wall
clock counts restart as the last suspicion. The optional `recovery_sink` receives
only a fixed code, local light id, k and epoch (32 journal entries retained).
The diagnostic window is not a bound on device execution lifetime.

Uniform defaults use the verified temporary static display on every emitting
Canvas square, including the control square. This needs authenticated reviewed
membership and fresh layout evidence, but can bypass orientation confirmation.
Unverified membership/display support refuses `unsupported`; an expired otherwise
verified layout refuses `cache-stale`, after stopping local work. During
playback, observed power, brightness or current-effect divergence cancels without
restoration. A queued frame cannot turn the panels back on after that cancellation;
the controller supplies `intent_on=True` only for an explicitly accepted new
Start. Frame refreshes never reassert power or brightness because an observation
differs. The adapter implements interface v2: callers pass the original
`DispatchContext` and inspect the returned `DispatchResult` outcome, error,
cancellation and quarantine epoch, then explicitly unwrap frame/pairing data.
Missing contexts refuse `deadline-exceeded`; Stop still cancels locally first.
Refresh never clears quarantine; recovery explicitly supplies the matching epoch
to `reconcile(epoch=..., context=...)`. `snapshot()` exposes detached observation,
dispatch/drain accounting and normalized reconciliation evidence; relaxation is
identified separately from an ordering proof. Local frame remaps can change only
the program of the current complete receipt, with a recomputed canonical hash.
Connection changes are prechecked without I/O; this direct-only adapter refuses
unbound HA routes/fallback. These interfaces preserve HTTP/JSON/MQTT contracts
and do not establish firmware commissioning.
The controller wires `end_playback(generation, end)` to the matching owning run
and records the supplied foreign/none end without scheduling a look; cancellation
hooks run outside snapshot locks. Uncertain results always carry the fixed
`ambiguous-command` word; public truth retains its ordered guard precedence.
A proven pre-send deadline refusal is `deadline-exceeded`.
Installed-firmware review must verify the temporary display's current selector
(`*Static*` versus `*Dynamic*`), T=0, version fields, parent reads, Lines connectors,
and tolerance of client RST on every exchange. An unreviewed reserved selector
such as `*Dynamic*` is unknown and re-polled, never alone a foreign takeover.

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

Licensed under [GNU AGPL version 3](LICENSE).
