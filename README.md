# lightycon

lightycon is the light controller of the house, formerly Farbspiel. The current
service controls an upper/lower pendant pair through MQTT v5 and provides a local
web page, named lightycon, and an HTTP API. It does not discover devices or start
playback on restart.
The existing Farbspiel filenames, HTTP headers, JSON keys and MQTT suffixes are
retained for compatibility.

In v3, **Light on** returns at the saved brightness (including the brightness
suggested by the last selected scene). Brightness changes also apply to a running
scene on its next frame, or to a supported native effect, without restarting its
timer. Readers use `capabilities.brightness` to show the control only where the
active route supports it. A v2-shaped pendant settings request supplying brightness
now returns 400 `unsupported` when the pendant is unpaired or its HA route is
unbound. The agreed reader/fake rollout gates still apply.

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

For a non-listed direct v3 pendant, provision a service-owned MQTT credential
copy (`0600` in a `0700` runtime directory) at its `credential_file`. Pre-create
its `pendant_recovery_file` as `{}` with mode `0600` in its own service-owned
`0700` directory, outside `<state>/lights/`. Set both `pendant_topics`; a recovery
profile is optional. The [v3 example](docs/v3-runtime.example.json) includes this
setup with the default loopback broker, a direct Sky with an absolute credential
path (the file may be absent, giving `needs-secret`; its service-owned `0700`
directory must exist), a Canvas selected via HA with ordered
`[direct, ha]` routes, and listed-only WLED.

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

## Opt-in v3 runtime

`FARBSPIEL_V3_ENABLED=1` selects the experimental v3 process. Every other value,
including an absent flag, retains the frozen v2 process and import graph. The v3
rollout/reader and commissioning gates in [contract v3](docs/contract-v3.md) still
apply; this switch is not deployment approval.

When `/api/status` reports contract v3, the built-in page shows a short notice
directing users to the home dashboard and stops polling. It offers no controls
in v3; contract v2 keeps the existing page and strict status validation.

Set `FARBSPIEL_V3_CONFIG_FILE` to an absolute private JSON file and
`STATE_DIRECTORY` to one existing service-owned directory with mode `0700`
(systemd `StateDirectory=`). It must differ from `FARBSPIEL_STATE_DIRECTORY`.
The config file is service-owned `0600` in a `0700` directory. Symlinked paths,
hardlinked files, unsafe ownership/modes, duplicate/unknown JSON keys, inline
credentials and conflicting physical outputs fail activation. No discovery runs.
V3 startup refusals log one value-free diagnostic, for example
`farbspiel: startup failed: configuration stage=option light=pendant field=pendant_recovery_file check=symlink`.
Stage, field and check use fixed labels; `light` is the validated public config id,
or `-` when no light is identified. Unknown keys name their containing schema
field. Paths, device addresses, credentials and exception text are never logged.
A held runtime lock reports `field=runtime.lock check=busy`. Configuration
tracebacks omit chained private input errors.

**Rollback and partial corruption.**

A rollback can encounter per-light private files written by a newer build.
Unknown formats, malformed JSON and incompatible bindings block only the
affected light. The service and other lights, including the pendant, continue
to work. The journal records a fixed value-free line such as
`v3-private-state-refused light=sky reason=content-unreadable`;
`binding-mismatch` and `recovery-unreadable` identify retained binding and
recovery refusals. `recovery-busy` identifies a held Hue recovery lock, and
`recovery-write-failed` identifies a failed HA recovery migration write; these
conditions block control and are reported separately from unreadable content.
These are journal log labels only. Public status uses the existing contract v3 states and
reasons: an inert light is `unsupported`, and rejected recovery stays blocked
under its adapter's existing quarantine rules.

The service leaves unreadable files in place without rewriting or deleting
them, including during maintenance and shutdown. Retain those bytes for the
operator; restart with a compatible build or restore an explicitly reviewed,
matching backup. Never discard recovery evidence just to make a light start.
This also applies to unknown fields in a supported private journal or binding
format, including nested recovery records: the entire file becomes read-only
and the owning light stays quarantined or inert. Known legacy shapes still
migrate (including Sky bindings, Hue bindings, HA schema 1, old physical
fingerprints and first Nanoleaf panel membership). Device payloads explicitly
stored as opaque evidence retain their fields. Hue shutdown attempts every
admitted adapter's final save and releases every recovery lock even when a
save fails; it reports only an error count. Busy or rejected evidence is never
saved at shutdown, while admitted transient write failures get a final retry.
Global configuration, state-directory checks, the service's single-instance
lock, runtime binding-manifest custody, runtime route-journal custody/locks,
and the Sky binding/runtime-lock custody still refuse service startup.
Credential provisioning checks also remain startup requirements. In contrast,
unsafe or inaccessible Hue recovery journals remain local quarantine failures;
Sky state failures quarantine that light. Unreadable Sky pin content makes that
light inert; unsafe or inaccessible pin storage retains its `needs-secret`
state. For the pendant's configured recovery file, a symlink, hardlink,
directory, FIFO, 0644 mode or wrong owner stops the service; corrupt content
or EACCES quarantines the pendant. Unrelated backup files and stray symlinks
are ignored by the per-light custody preflight. A stray non-0700 subdirectory
or an unsafe `.pending-*` file in a light directory still stops the service,
as before. Unknown or corrupt per-light content, including JSON nested
more than 64 containers deep, is contained locally. A pendant binding mismatch
makes the pendant inert and reports its `/api/status` state as `unsupported`.
File and request limits remain enforced.

Scheduler diagnostics name the public light id, fixed surface and validated
error word, for example
`v3-scheduler-refused light=sky surface=health error=needs-secret`.
`v3-scheduler-error` uses the same fields, with `error=internal` for unexpected
exceptions; unknown words/surfaces become `other`. Each code logs at most once
per minute per light, even if its surface or error changes. For refusals,
`surface=` names the first refusing surface in each minute window. If diagnostic
construction or logging fails, the scheduler attempts the bare fixed code once;
even failure of that fallback cannot escape into the scheduler. The Hue event
pump logs `v3-scheduler-error light=- surface=events error=internal`, at most once
per minute per bridge. Private exception text and transport details are never
logged.
The [example](docs/v3-runtime.example.json) uses documentation addresses and
placeholder paths; it is not commissioning evidence.

The root has only `lights` (1..16 entries, including exactly one `pendant`). Each
light requires `id`, `name`, `kind` (`pendant`, `hue`, `nanoleaf`, `lametric-sky`,
`wled`), `route` (`direct` or `ha`), `devices`, reviewed `physical_outputs`, and
boolean `listed_only`. Optional keys are boolean `house_enabled`, `endpoint`
(`address`, `port`, optional boolean `tls`), `credential_file`, `options`, `ha`
and `routes`.
Endpoints are numeric private/loopback/documentation IPv4; HA requires HTTPS
outside loopback. `devices` uses the contract's typed public references;
`physical_outputs` must enumerate underlying direct destinations and HA aliases.
`options` accepts WLED `segments`, Nanoleaf `panels`, `verified_canvas` and
`orientation_confirmed`; the verification flags require real commissioning.
Pendant-only options are `pendant_topics` (two distinct, nonoverlapping MQTT base
topics in upper/lower order, no wildcards), `pendant_recovery_file` (an existing
private recovery file), and `pendant_recovery_profile` (the closed
`z2m-direct-v1` finite recovery/physical-report attestation). Profile numbers,
booleans and bounds are validated before construction; there are no guessed
broker/device defaults. The profile's positive device-read and colour-preserves-
power attestations and negative optimistic/cache attestations require review.
Hue-only options are `bridge_id`, `bridge_mac`, `binding` (the exact private
`HueBinding` JSON shape from [the adapter interface](docs/adapter-interface.md))
and `recovery_directory` (an existing private `0700` directory). Bridge identity
and recovery directory must be supplied together; omit `binding` for bridge-only
pairing as described below. An explicitly supplied binding must remain complete.
Bridge ID must match its MAC; every area on one endpoint
shares that identity, recovery directory and authority source. One bridge ID
cannot be assigned to different endpoints. Each area's public MAC reference
must match the bridge MAC, and areas cannot overlap bound light resources
even when their declared output labels differ. Private binding changes retain the
old recovery evidence and block that light until reviewed retirement.
HA requires explicit `entities`, `reviewed:true`, the providing integration's
shipped recovery `profile`, and its dedicated non-admin `user` identity. A
structurally valid but unreviewed/unknown profile leaves that route `ha-unbound`;
it does not refuse unrelated lights or open a client/journal.

For multiple routes, `routes` replaces the row-level `endpoint`,
`credential_file` and `ha` fields. Each entry has `route` plus those route-specific
fields. The only two-route order is direct first, optional HA second. For example,
a Sky row can declare `routes:[{"route":"direct","endpoint":{"address":
"192.0.2.20","port":4343},"credential_file":"/path/to/runtime/sky-authority"},
{"route":"ha","endpoint":{"address":"127.0.0.1",
"port":8123},"ha":{"entities":["light.reference_sky"],"reviewed":true,
"profile":"reviewed-integration","user":"reference_user"}}]` and `route:"direct"`.
The row's required `route` explicitly selects the initial constructor and
authority; declaring another route never selects it on an error. A Sky starts
direct under contract A8. Separate drivers do not silently replace one another.
An owning module may implement explicit connection selection through the existing
contract only after its complete binding/profile and route truth are validated.
Without that implementation, it must refuse selection/fallback without effects.

Authority enters through `credential_file`, never JSON material. Existing files
must be service-owned regular `0600` files with one link, in a `0700` directory.
HA routes also accept `0400` files and `0500` parent directories; the one-shot
check below describes systemd delivery and ownership requirements.
Missing authority stays unpaired/needs-secret. Hue and Nanoleaf button jobs save
new authority privately under the shared bridge or light state directory using
file-fsync/replace/directory-fsync. Refused or late saves restore the prior
authority (or absence) before readers can load a candidate, and emit only a fixed
diagnostic. No token, endpoint, path or HA binding is exposed in API JSON or logs.
Repeated pending presses retain the first 202's 30-second deadline; expiry or a
service restart leaves no running job and never initiates a retry automatically.
Nanoleaf's scheduler tick drives its two-second pairing polls. Direct Sky uses
the owning module's runtime directory and clock; its pairing route passively
validates a privately provisioned key that can appear after startup, without
creating or copying it. Pendant pairing only validates existing MQTT authority.
Listed-only lights have inert adapters: no credential load, transport, refresh,
pairing job or per-light state file. Missing optional Hue/direct Sky drivers
remain visible as `unsupported` and cannot drive. An unlisted direct pendant
requires a registered owning driver before activation; this prevents the switch
from silently dropping the required v2 MQTT stream. The example configures a
non-listed direct pendant without a recovery profile; provision the private files
described under Configuration before constructing the runtime.
HA pendant operation also requires a genuinely reviewed providing integration;
the shipped profiles do not establish MQTT/pendant integration recovery.

Optional `hue`, `lametric_sky` and `pendant` modules export
either `build_runtime_adapter(context)` or the strict
`build_runtime_adapter(row, *, clock, on_foreign)` seam. Signature binding picks
one call before invocation; an exception never retries construction through a
different signature. The pendant uses the strict seam. This is a private
construction boundary, with no wire-schema change. `context` supplies:

- `row`, including the explicitly selected endpoint/authority, all ordered
  `routes`, public config/devices and validated private `options`;
- `clock` and `state_dir`, the light's service-owned `0700` directory;
  `directory()` reserves that directory after checking its retained binding;
- `journal(initial=..., name="recovery")`, locked recovery storage with atomic, fenced
  `save(value, deadline=..., is_current=...)` and service-managed close. Journals
  are isolated by route automatically; names distinguish ledgers within a route.
  Missing existing journals are never silently reinitialized;
- `custody()`, with validated authority loading and fenced button-job storage,
  and `private_file(path)`, whose `read()` rechecks the opened inode. These
  helpers and the context suppress private values in repr; modules must never
  log material, paths or private rows;
- `on_foreign(generation=None)` and `set_on_foreign(adapter)`, wiring a cached
  foreign notification to the controller's foreign/none end. Deferred callbacks
  carry the owned adapter generation. Admission requires a callable
  `set_on_foreign`, successful callback wiring, and `adapter.clock is context.clock`.
  Every supplied `tick` must accept `context=` without other required arguments;
  pendant admission requires it plus `apply_step`, `pendant_snapshot` and
  `correct_bare_on` with their documented signatures. A refusal closes the
  returned object; an
  unusable unlisted pendant refuses v3 activation entirely;
- `register_close(callback)` for additional resources, and service-wide
  `connections.get(kind, endpoint, create)`, serialized by physical controller.
  Shared resources use the same physical endpoint identity;
- `controller()` for Hue's shared bridge resources: `owner`, `custody`, `lock`
  and `pairing_job`. The owner derives from the direct bridge endpoint and also
  keys API pairing lanes/controller permits, independent of the selected route.
  Every area uses this same custody object; serialize button-job access with
  its lock and retain the one job's original deadline across repeated presses.
  Areas may omit a credential source or name the same private file; conflicting
  source files for one bridge refuse the inventory before state writes;
- `route_adapter("ha")`, constructing the declared HA route with its own
  endpoint, authority, reviewed binding/profile/user, route journal and shared
  HA budget. It is cached and closed by the service. Missing/unreviewed bindings
  return `ha-unbound`; missing authority returns `needs-secret`. This helper
  performs no selection or fallback. A combined Sky module may still refuse
  route selection until its own reviewed integration is implemented.

The runtime closes each returned adapter after draining requests and workers.
Do not also register the adapter's own close; register shared/extra resources
once. Constructors perform no output/discovery and use only these injected
services. Hue's merged constructor accepts the context and shares its bridge
using the runtime's common custody path. The runtime installs that custody as
the bridge's fenced store callback before scheduling any button job. A single
bridge event reader runs separately from playback, and shutdown interrupts its
read through the owning transport's abort hook. Guard observations share one
one-second schedule per bridge and retain their original dispatch context.
House preflight receives the same complete, timestamped guard snapshot; reading
it cannot renew freshness or perform transport I/O.
Pairing polling preserves the bridge's
first-202 pairing deadline. The production Hue seam has a DTLS 1.2 PSK codec,
but streaming remains closed pending physical commissioning; pairing,
observation and supported power operations are admitted, while
scene Start refuses `unsupported`. Test stream injection supplies no physical
commissioning evidence or permission to open the production gate. Direct/HA route eligibility
and the Hue ownership guard remain owning-module responsibilities.

The pendant constructor receives its validated `pendant_*` options, explicit
runtime clock and foreign callback, and returns a closeable adapter. Its recovery
journal must be provisioned during reviewed commissioning. The scheduler calls its real
`tick(context=...)` result alongside health and matching-epoch reconciliation.
The engine dispatches `apply_step(settings, phase, programs=..., context=...)`
with the committed effective recipe, uses the shared producer `step_delay`, and
takes actual `sent`, `lamps` and `mqtt` from `pendant_snapshot()`. It does not
substitute generic samples for native fade horizons. Still scenes are scheduled
once per generation; uncertain work is never replayed automatically. Nanoleaf's
existing no-argument, no-result `tick()` remains its separate legacy scheduler
protocol; it owns its refresh/recovery cadence internally.
Ordinary pendant MQTT disconnect/offline observations pause the current run and
resume at its current phase with a fresh first frame after health returns.
Foreign commands end playback without a look; no compensating OFF is sent.
Alongside zero-argument cancellation, `set_on_foreign_summary` receives a bounded
typed notification containing lamp, normalized state/colour flags, monotonic
arrival time and a private detection sequence for controller
acknowledgement. An interrupted run opens v2's per-lamp correction window,
debounced until 0.7 seconds after the last non-retained foreign command. As in v2,
bare ON, dimmed ON and commands without state or colour receive the inherited
`{color_temp: 427, transition: 2}` payload unless the coalesced state is OFF.
Colour flags accumulate for the whole window; choosing a colour or colour
temperature, opaque commands and OFF receive no correction. Commands
received while idle cannot open a correction window.
For the direct pendant without a recovery profile, an owned lamp's OFF report
also ends playback as foreign/none. The adapter latches that detection under
the same lock used to admit frames, as it does for a person's `/set` during
owned playback, so an ordinary or replacement frame cannot overtake the
controller's queued stop. Continuing frame handoffs preserve this fence. The
controller acknowledges each detection by sequence on every merge outcome,
including idle or stale events; an older acknowledgement cannot clear a newer
detection. Idle commands do not latch the fence, and ordinary cancellation or
a fresh Start clears it. A report alone publishes no correction. Reports
following the service's own OFF retain their
per-lamp echo window, bounded to at most three seconds (§11 A11).
A late OFF report within 2.7 seconds of another sender's OFF or TOGGLE `/set`
for that lamp does not end a newer run either; a new command still does.
New control, cancellation, connectivity loss, uncertainty and shutdown fence old
corrections. Eligible lamps share one `correct_bare_on(lamps)` dispatch, with
0 seconds of added inter-lamp delay: the adapter's one-second look floor applies
to the pair, as for ordinary paired MQTT output. Publications remain serialized
through their individual handoff receipts. Corrections are never retried or
replayed after refusal.
Per-light scheduler refusals and exceptions use `v3-scheduler-refused` and
`v3-scheduler-error` with the fields and bare-code fallback described above,
at most once per minute per light/code. The Hue event pump has its own per-bridge
minute budget. Actual tick results still control retry timing; a deadline refusal
does not establish freshness.
Hue also emits value-free `hue-guard-lapse reason=...` warnings, limited to once
per reason/minute per bridge. They distinguish event loss causes, safe adapter
error words (or other failure classes), auth, epoch races and cancelled fences.
A quiet bridge's idle reconnect that recovers at once, stops no output of ours
and finds nobody else in control is logged at INFO only, which the service does
not print by default.
A superseded area reply gets one fresh
GET within its original budget; empty SSE keepalives do not invalidate the guard.

State layout is `runtime.lock`, then `lights/<id>/binding.json` and
`lights/<id>/routes/<direct|ha>/<name>.json` with a matching `.lock`;
button-created per-light authority stays in `lights/<id>/credentials/authority`.
Hue bridge authority lives in `controllers/hue-<fingerprint>/authority`, shared
across areas and retained if any area is removed. Journals preserve uncertain work and A9
backoff across restarts. Fingerprints cover physical device refs/output bindings,
kind, declared routes and endpoints, HA entities/profile/user, segments,
panels and pendant topics. Names, house participation, commissioning flags and
explicit default options do not change this physical fingerprint. Adapter-owned
recovery bindings likewise exclude non-physical flags and display names. Exact
pre-upgrade bindings computed from the current configuration remain readable,
including pending work, quarantine, clearance and incident history; the next
save records the physical binding. Sky updates its separate binding file while
retaining recovery and pin bytes. Legacy hashes cannot prove equivalence after
a simultaneous display/config edit: first load and save under the unchanged
configuration, then make that edit. Physical binding mismatches still refuse.
The first explicit Nanoleaf `panels` membership may replace the empty membership
when every other fingerprint field is identical, the manifest has no legacy
binding and every listed direct/HA ledger is null or idle. Any existing direct
recovery journal must also match the exact empty-membership adapter binding.
For a pre-upgrade journal this includes the current house participation and
fallback flags; new physical bindings exclude those flags. The first-panels
deploy must preserve every other physical field. Runtime startup atomically
updates only `binding.json`,
retaining the journal manifest and paired authority. The adapter adopts its idle
empty-membership journal, preserving counters, suspicions and events; its next
persist records the new binding.
Operator tools refuse this transition. Later membership changes, removal,
additional fingerprint changes and non-idle recovery still refuse.
Changing the initial route
reopens its separate ledger without reinterpreting another route's recovery.
Unresolved work, active diagnostic monitoring or an opaque recovery format on
the inactive route blocks that change: select the original route for its owning
adapter to finish recovery. A route change cannot bypass quarantine.
Legacy bindings are recognized only when their complete physical fingerprint
matches a declared route; their original journal stays in place and the other
route gets separate storage. Unrecognized or incompatible bindings retain the
protective refusal. A genuine mismatch leaves that light unsupported and preserves
its evidence; other lights remain usable.
Missing/corrupt existing journals still fail closed.

### Hue bridge-only pairing and binding readout

Pairing does not require an entertainment-area binding. Configure a direct Hue
row with `listed_only:false`, its endpoint and bridge MAC device reference, and
`options.bridge_id`, `options.bridge_mac`, `options.recovery_directory`. Omit
`options.binding` entirely. A null or incomplete supplied binding still refuses
configuration. Keep real bridge identities, endpoints and bindings in the owning
deployment's private configuration; they do not belong in this public repo.

Before pairing this row reports `paired:false`, `state:unpaired`,
`connection.blocked:not-paired` and `capabilities.pairing:link-button`. After
validated durable pairing it reports `paired:true`, `direct_paired:true`,
`state:unsupported`, `connection.blocked:unsupported`. All output capabilities
stay false, layout/effects are `unsupported/not-supported`, and no output is
enrolled. Start and default/off looks are refused; unrelated bound lights keep
working. These are existing contract v3 §2 words, with no wire changes. Until
stored authority validates, the scheduler runs only pairing polls and this row
logs nothing. After pairing, only bridge health runs with the validated key;
expected health failures log `v3-scheduler-refused` with the error word, never
`v3-scheduler-error`. Current, layout, effect-list and hue-guard stay unscheduled.
Reachability never authorizes output without review.

Deploy that private bridge-only row through the deployment's normal review
path. Request `/api/pairing/start` for its public light ID, then press the
bridge's link button. Pending replies are 202 with `paired:false`; repeated
requests retain the first request's 30-second window. Polling, authenticated
validation and durable key custody are the same as for a bound area. Wait
for `paired:true`; the key remains service-owned and is never operator output.
Then perform the readout:

1. Stop the v3 service unit. The tool refuses while the service holds the shared
   runtime lock.
2. Run `hue-binding-readout` as the service identity, with access to the same
   private config and state directory. Use an existing service-owned `0700`
   output directory and a new filename.
   `--state-directory` can be omitted when the service's `STATE_DIRECTORY` is
   already set.

   ```sh
   sudo -u lightycon -- python3 scripts/hue-binding-readout.py \
     --config /path/to/private/v3-runtime.json --light area \
     --state-directory /path/to/private/v3-state \
     --output /path/to/private/review/binding-candidates.json
   ```

3. Start the v3 service unit again, including after a readout refusal. Check the
   baseline: contract 3, MQTT connected, and the lights' states unchanged.
4. Review the candidate output privately. It contains `{"bindings":[...]}`, in
   private area-ID order; every entry already passes the runtime binding validator
   unchanged. The tool resolves CLIP v2 entertainment configurations, renderer
   services, lights and device ownership. `Element N`, `kind:other`,
   `path_role:outer` are placeholders; channel indices follow sorted native
   channel IDs and `strip_order` initially includes every local channel. Review
   names, physical kinds/roles, membership and the actual TV strip order before
   approving a binding. These proposals do not establish physical layout or
   commissioning. The unchanged validator requires at least two channels in
   `strip_order`. The tool skips whole areas it cannot represent or whose members
   cannot be resolved, while writing the representable candidates. Its JSON
   summary includes `skipped:<count>` and a `reasons` object with counts by the
   fixed reason words `unrepresentable-area` and `unresolved-members`, with no
   area identities.
   Only when no area is representable does it refuse with `unsupported-area`
   and write no candidate file; that refusal summary also includes `skipped`
   and `reasons`. Review the candidate before sealing: changing a sealed
   physical binding requires the documented rebind or retirement repair below.
   Display names may change after legacy recovery bindings have migrated.
   Before sealing, run the attended `identify` procedure below on this paired
   bridge-only row to map the raw proposal's whole lights and channels. Keep
   `options.binding` absent until that review is complete; sealing a guess
   creates a bound fingerprint that later needs the rebind repair.
5. Seal the selected, reviewed binding into that row's `options.binding` through
   the owning deployment's private configuration and review path, then deploy
   and restart. Keep the endpoint, bridge identity, recovery directory, device
   refs, output labels and declared routes unchanged for this transition. The
   exact bridge-only fingerprint with no journals or legacy recovery is treated
   as fresh once: `lights/<id>/binding.json` receives the bound fingerprint in
   the same directory. The shared `controllers/hue-<fingerprint>/authority` is
   keyed only by endpoint and survives unchanged; no new pairing is required.
   Normal health/layout validation can then make the area ready. Changes to an
   already bound area, physical identity or retained recovery still block for
   review and preserve the evidence. Streaming commissioning remains separate.

The readout never pairs or writes bridge state, reads only the stored authority
(no deployment-credential fallback), and prints a value-free JSON summary with
area/element/channel counts, `skipped` and `reasons`, or a fixed refusal word in
`error`. An `unsupported-area` refusal also includes `skipped` and `reasons`.
For `ConfigurationError`, `error` keeps the `operation-failed` prefix and appends
`stage=<stage> light=<id-or-> field=<field> check=<check>`, using the same
code-owned labels and validated public light ID as startup diagnostics, with
`output` as a tool-only stage. The ID names the failing inventory
row, including a non-target light, or `-` when no validated ID is available.
The `output` check also uses `-` because it runs before the target row is selected.
Paths, configuration/credential values and underlying exception text are never
included. The refusal still exits `2`.
Adapter warnings are silenced for the CLI. It writes and fsyncs a private `0600`
temporary file in the owned `0700` output directory,
then atomically renames it to the new single-link output file without replacing
an existing file or symlink, including one created during the read. Failed
writes remove their temporary file. A crash during a write can leave a private
`.pending-<hex>` file in the output directory; the operator removes that leftover
privately. A directory-fsync failure after the rename
can leave a complete candidate file, never a truncated one. Exclusive rename
requires Linux or macOS support; unavailable support fails closed. Config, state and
authority have the same owner/mode/no-symlink custody requirements as the runtime.
Do not print, log, publish or commit the private candidate file or authority.

Repair a genuine rebind only as a reviewed private commissioning action: stop
the service, retain a private backup of the old binding, recovery and authority,
and establish retirement of all potentially effective old work using that
binding's drain/closure evidence and reviewed delivery/recovery window. Reconcile
the old physical outputs and verify the new ownership/route binding. Only then
archive the entire old per-light directory outside the active `lights` tree
(preserving `0700`/`0600`, with a recorded rollback path), and start with a fresh
directory for the reviewed binding. Never delete or overwrite a pending ledger
to unblock a light. Earlier experimental fingerprint formats also require this
reviewed retirement; they are not silently migrated. Failed atomic writes remove
their private scratch files; startup removes stale safe `.pending-*` files only
after obtaining the exclusive runtime lock.

Shutdown cancels local
output without a look, drains workers, closes adapters and flushes journals.
Health/current polls use the adapter budgets at ten seconds (never below five);
the floor counts every attempt from its start, including timed-out I/O. Failed
observations remain due without advancing freshness and retry no sooner than
one second (five for health/current/reconciliation). Due surfaces rotate fairly.
HA event visits drain to idle within 128 messages and the original deadline;
a saturated stream disconnects and ends owned playback without a look.
Nanoleaf's own `tick()` uses six seconds and refreshes static data at 296 seconds.
Other static refreshes use 300 seconds. Recovery runs while stopped/offline and
trusts matching-epoch adapter clearance, including A7 relaxation, without resuming.

The default v3 library is `library_v3.Library(SnapshotStore(state_dir), ...)`,
using the dedicated configured v3 state directory and the complete trusted
adapter configuration. Scene edits, maps, overlays, favourites and preferences
persist under the [storage-v3 protocol](docs/library-integration.md); startup
restores idle, without a timer or sent frame. The runtime binds one controller
and maintenance loop, normalizes captured end timestamps to v3 precision, and
performs the API's bounded final save on close. Status and other API responses
say `X-Lightycon-Library-Durable: true`. Tests may explicitly inject MemoryLibrary
through `library_factory(state_dir)`; those responses say `false`. The closed
contract JSON has no extra field. V2 storage is never opened by the v3 process. The v3
API's existing loopback peer restriction remains in force independently of the
producer's listener/Host/network allowlists.

## Operations

### Private Nanoleaf panel readout and first membership

After direct pairing, read the exact emitting membership before enabling a
Canvas display. Stop the v3 service in an announced quiet slot and run as its
identity, with the existing private config and state and a new output filename
in an existing owned `0700` directory:

```sh
python3 scripts/nanoleaf-panel-readout.py \
  --config /path/to/private/v3-runtime.json \
  --state-directory /path/to/private/v3-state --light reference-light \
  --output /path/to/private/panel-candidate.json
```

The shared runtime lock must be free. The tool requires a directly selected,
paired Nanoleaf light with stored authority; it never falls back to deployment
credentials. HA-routed, listed-only, incompatible bindings and quarantined
adapters refuse. Only health and layout GETs are sent; no pairing or device
write occurs. The cached geometry is read before orientation projection, so
an unconfirmed rotated Canvas still exposes its emitting membership. The
emitting control square is included; accessories and unknown shapes are not.
The new `0600` file contains `panels` (sorted renderable ids) and `rotation`
(`"0"`, `"90"`, `"180"`, `"270"` or `"other"`). Stdout contains only emitting,
accessory and unknown counts, the rotation class and `shapes_supported`, or a
fixed refusal word in `error`. Shape support does not verify installed firmware
or approve membership. Output custody, exclusive atomic publication, fsync,
no-replace race protection and private pending-file handling are the same as
the Hue binding readout above. Never publish or commit the candidate file.

For `ConfigurationError`, stdout's `error` keeps the `operation-failed` prefix
and appends `stage=<stage> light=<id-or-> field=<field> check=<check>`. These are
startup diagnostics' code-owned labels, with `output` as a tool-only stage,
and the validated public light ID of the failing row (which may be a
non-target light), or `-` before an ID is validated. The `output` check also uses
`-` because it runs before the target row is selected.
No paths, configuration/credential values or underlying exception text appear;
the refusal still exits `2`.

Privately review the emitting membership, then change only `options.panels` in
the deployed config for the first-panels deploy. Keep every other setting
unchanged, including house participation and fallback; leave `verified_canvas`
and `orientation_confirmed` false. Start the runtime once to accept this first
membership with idle ledgers on both routes, preserving the paired token and
recovery history. Stop it again before the orientation check below. Tools never
accept first membership on the runtime's behalf: a candidate that adds panels
before runtime acceptance refuses without rewriting `binding.json`.
Changed/removed memberships and non-idle
ledgers require the reviewed genuine-rebind procedure above, never a ledger
deletion or an automatic re-pair.

### One-shot Nanoleaf orientation check

Only a person looking at the wall can confirm the DIRECT Canvas rotation.
The check uses spatial playback's own converted geometry, including when
`options.orientation_confirmed` is false. It never sets that option or enables
spatial playback. It requires a paired, directly selected Nanoleaf light,
`verified_canvas: true` and an exact reviewed emitting `panels` membership.
HA-routed, listed-only and unsupported lights refuse before any display write.

1. Stop the v3 service unit in an announced quiet slot. This pauses control of
   every light, including the pendant. Keep it stopped until the check exits;
   prevent concurrent operator, timer or socket starts. Follow the service
   identity, config, state and credential custody guidance in the HA check
   section below, including its DynamicUser precautions.
2. Create a private `0600` CANDIDATE configuration from the deployed config,
   changing only `options.verified_canvas` to `true` for the target light.
   Retain the already accepted emitting `panels` and leave
   `orientation_confirmed` false. These two commissioning flags are not
   fingerprinted. Run the check as the service identity against that candidate
   and the existing state; never start the live service with this unverified
   candidate:

   ```sh
   python3 scripts/nanoleaf-orientation-check.py \
     --config /path/to/private/v3-runtime-candidate.json \
     --state-directory /path/to/private/v3-state --light reference-light --hold 20
   ```

   The shared runtime lock refuses concurrent v3 control. Stored direct
   authority takes precedence over the configured credential file, exactly as
   in the runtime; the check never pairs, discovers or chooses another route.
   Credentials must remain accessible to the stopped service's identity. A
   stopped unit's vanished `LoadCredential` path cannot be reused.
3. After the tool exits, verify the prior power, brightness and effect baseline
   is back. Review any failure or `changed-by-someone-else` result before
   resuming automation. Restart with the deployed configuration, retaining its
   unverified flags until the observed result and required firmware review have
   been accepted.
4. Ask the person who watched the pattern: **"As you face the wall, are the red
   panels along the top and the green panels along the left?"** Record
   yes/no from what they saw during the hold. A tool verdict of `passed` means
   the display/restore sequence passed; it does not confirm the wall direction.
5. On yes after a successful check and the required installed-firmware review,
   set `options.verified_canvas: true` and `options.orientation_confirmed: true`
   in the private deployed configuration through the normal review gates.
   On no, open a ticket and retain the unverified flags.

The orientation check supplies display/restore and human direction evidence;
it does not close the remaining installed-firmware items: the temporary
display's current selector (`*Static*` versus `*Dynamic*`), T=0, version fields,
parent reads, Lines connectors and tolerance of client RST on every exchange.
Record those reviews separately before claiming complete firmware acceptance.

The hold defaults to 20 seconds and accepts values greater than 0 through 60.
Panel centers with normalized `y <= 1/3` are red. Of the rest, centers with
`x <= 1/3` are green; all others are dim white (RGB 24/24/24), at 70% master
brightness. The bounds include emitting footprints, exactly as in spatial
playback. Red wins the overlap. The emitting control square counts as an
ordinary panel; accessories do not emit. Layouts without distinct red and green
bands refuse because they cannot answer both parts of the question.

For an exact restore, first select a listed native effect and retain a nonzero
brightness, even if power is off. Prior `*Static*`, `*Solid*`, other reserved or
unlisted effects and zero brightness refuse before any write: the closed adapter
surface cannot reconstruct their exact prior state. The tool records power,
brightness and current effect, applies one verified temporary static display,
reads back with one short settle retry, holds, then compares again immediately
before restoration. Power must be on and brightness 70; either `*Static*` or
`*Dynamic*` identifies the check's temporary display, including a switch between
them during the hold. For a prior off state, brightness is restored before a
separate final off write. The tool restores only if that state still belongs to
the check, and confirms the prior state with a bounded readback retry. A detected
foreign change leaves the light alone. State/effect reads do not expose
individual pixels: an external change that leaves power and brightness unchanged
and the effect readback at `*Static*` or `*Dynamic*` is not detectable through this
API. Uncertain writes retain the runtime's quarantine;
the tool never retries them or bypasses recovery.

Stdout contains one JSON line: public light id, rotation class
`0/90/180/270/other`, counts for red/green/white, fixed step outcomes, verdict and
the `restored` boolean. It contains no panel ids, device identities, effect names,
addresses, credentials or snapshot values. Exit codes: `0` passed, `3`
changed-by-someone-else, `2` refused, `128 + signal` interrupted-restored, `1`
failed. SIGINT, SIGTERM and SIGHUP end the hold and allow restoration to finish;
repeated signals never cancel restoration. If `restored` is false after a
display attempt, inspect the wall and resolve the result before continuing.

For `ConfigurationError`, the failed step's `message` and the final result
step's `message` keep the `operation-failed` prefix and append
`stage=<stage> light=<id-or-> field=<field> check=<check>`. The labels match
startup diagnostics: code-owned stage/field/check and the failing row's validated
public light ID, including non-target lights, or `-` whenever no public light ID
has been validated yet, including the `env`, `state-dir`, `config-file` and
`config-json` stages.
Paths, configuration/credential values and underlying exception text stay
private. Configuration refusal still exits `2`.

### One-shot HA route check

Stop the service unit containing v3 first. **This pauses all light control,
the pendant included, so use an announced quiet slot.** Run as its service user
with the existing private config and state directory. This command **changes
one light**, takes the runtime lock, and reuses its HA adapter, transport,
budgets and durable recovery journal:

```sh
python3 scripts/ha-route-check.py --config /path/to/private/v3-runtime.json \
  --state-directory /path/to/private/v3-state --light reference-light --hold 3
```

The endpoint and reviewed binding come from the selected or available `ha` route.
The token is read once from its `credential_file` or, when that setting is
omitted, from `$CREDENTIALS_DIRECTORY/ha-authority`; `--credential-name`
selects another credential name. HA credentials must be service-owned `0400` or
`0600`, in a `0500` or `0700` directory, without symlinks or hard links. Existing config
and state custody requirements apply. A `LoadCredential` directory exists only while
its unit runs; a stopped v3 unit's credential path cannot be reused.

For production, run this only while the whole service unit is stopped. The shared
runtime lock stops the check from driving lights while v3 holds it; the pre-check below
protects v3's runtime directory and credential copy before the transient unit
starts. Keep the unit stopped until the transient unit has exited and removed
its runtime directory; prevent concurrent operator, timer or socket starts.
The pre-check is not an interlock against a later start. Afterwards, first review
and record the result (including any restoration failure), then restart the
original unit with `systemctl start "<v3-unit>"` and confirm
`systemctl is-active "<v3-unit>"`.

Before the quiet slot, check these **metadata only** on the deployment host as
root, substituting placeholders. Keep deployment details local; do not dump
the unit's environment, config or credential contents:

```sh
systemctl show "<v3-unit>" -p ActiveState -p MainPID \
  -p DynamicUser -p User -p Group -p UID -p GID \
  -p StateDirectory -p StateDirectoryMode \
  -p RuntimeDirectory -p RuntimeDirectoryMode -p RuntimeDirectoryPreserve
id -u "<service-user>"   # needs nss-systemd for a dynamic user;
id -g "<service-user>"   # otherwise rely on systemctl show -p UID -p GID
stat -Lc 'owner=%u:%g mode=%a links=%h type=%F' \
  "/var/lib/<state-name>" "/var/lib/<state-name>/v3" \
  /path/to/private /path/to/private/v3-runtime.json
test -r /path/to/protected/ha-authority && echo credential-source-readable
```

For `DynamicUser=yes`, record the resolved `User=` name (even if it was
derived from the unit name), `UID` and `GID` while the service is running;
the `id` results must agree. These namespace checks assume no additional
user namespace or alternate root; adapt them to the unit's setup if present.
An unset UID after stopping is not a fixed account to pass to `--uid`.
Check ownership in the running service's mount namespace too, using its
nonzero `MainPID` from above:

```sh
nsenter --target "<main-pid>" --mount -- stat -Lc 'owner=%u:%g mode=%a links=%h type=%F' \
  "/var/lib/<state-name>" "/var/lib/<state-name>/v3" \
  /path/to/private /path/to/private/v3-runtime.json \
  /run/farbspiel-v3 /run/farbspiel-v3/ha-authority
nsenter --target "<main-pid>" --mount -- readlink -e \
  "/var/lib/<state-name>/v3" /path/to/private/v3-runtime.json \
  "<configured pendant_recovery_file>" "<each configured recovery_directory>"
```

Every configured private path must already be canonical: `readlink -e` must print
it unchanged. Under `DynamicUser=yes`, write state paths as
`/var/lib/private/<state-name>/...`, never through the `/var/lib/<state-name>`
symlink; lightycon refuses symlinked paths at configuration time.

Verify the following assumptions before choosing either invocation:

- Use a privileged shell and the system service manager on a host supporting
  these properties. Replace `<v3-unit>` with the **whole light service unit**;
  replace the checkout, PATH, config, state, account and credential placeholders
  with the deployment's existing values. The transient unit does not inherit
  the original unit's environment, mounts, groups or other setup: reproduce any
  additional required setup before proceeding. `DynamicUser=yes` also implies
  `ProtectSystem=strict`, `ProtectHome=read-only`, a private temporary directory
  (`PrivateTmp=`, "disconnected" on current systemd unless set otherwise),
  `RemoveIPC=yes` and `NoNewPrivileges=yes`. Apart from that private `/tmp` and
  `/var/tmp`, writes to other persistent paths outside the state and runtime
  directories fail unless the original unit's `ReadWritePaths=`/`BindPaths=` are
  reproduced.
- The unchanged production config is `/path/to/private/v3-runtime.json` in these
  examples, with `credential_file: /run/farbspiel-v3/ha-authority`. Its file must
  be service-owned `0600`, single-link, in a service-owned `0700` directory.
  The existing v3 state and recovery directories must be service-owned `0700`,
  their private files `0600`, with canonical paths (no symlinks). Check the
  namespace view against `UID`/`GID`, not just the host view. Do not repair a
  custody mismatch by weakening permissions or replacing recovery journals.
- `RuntimeDirectory=farbspiel-v3`, mode `0700`, is exclusively used by this
  stopped service. The examples assume the default `RuntimeDirectoryPreserve=no`.
  The check must repeat its service-user `ExecStartPre` copy, `install -m 0600`.
- Confirm the credential source from the deployment's reviewed wiring. Use
  `-p LoadCredential=ha-authority:/path/to/protected/ha-authority` for a plaintext
  source, or replace it with
  `-p LoadCredentialEncrypted=ha-authority:/path/to/protected/ha-authority.cred`
  for a systemd-encrypted source. If provisioned in the manager's credential
  store, use `-p LoadCredential=ha-authority` or
  `-p LoadCredentialEncrypted=ha-authority` by identifier instead. A transient
  unit cannot inherit the stopped unit's credential directory. Identifier-only
  lookup can succeed without delivering a missing credential; the copy must
  fail closed before the check. Never put credential values in arguments.

**Fixed account variant:** use this only when the unit has a statically
provisioned service user and group. Substitute both `lightycon` account names;
the config and state must already belong to that fixed uid:

```sh
sh -c '
  systemctl cat "<v3-unit>" >/dev/null || exit 2
  case "$(systemctl is-active "<v3-unit>")" in
    inactive|failed) ;;
    *) echo "stop v3 first" >&2; exit 2 ;;
  esac
  systemd-run --uid=lightycon --gid=lightycon --unit=lightycon-ha-route-check --collect \
    -p LoadCredential=ha-authority:/path/to/protected/ha-authority \
    -p RuntimeDirectory=farbspiel-v3 -p RuntimeDirectoryMode=0700 \
    -p Environment=PATH=/run/current-system/sw/bin:/usr/bin:/bin \
    -p TimeoutStopSec=8min --pipe --wait /bin/sh -eu -c "$1"
' lightycon-ha-route-check '
  install -m 0600 "$CREDENTIALS_DIRECTORY/ha-authority" "$RUNTIME_DIRECTORY/ha-authority"
  exec python3 /opt/lightycon/scripts/ha-route-check.py \
    --config /path/to/private/v3-runtime.json \
    --state-directory /path/to/private/v3-state --light reference-light --hold 3
'
```

**DynamicUser variant:** use `DynamicUser=yes` and the **same `User=` name**
as the original unit, not the transient unit's name or a remembered numeric uid.
This assumes no statically provisioned account of that name: systemd would use
it even with `DynamicUser=yes`. Systemd's manager shares a dynamic user
allocation by name. Once the service
stops, that allocation can be released: the allocator tries a managed state
directory's owner, then a name-derived candidate, then another free uid. The
same name therefore does **not guarantee the same numeric uid across stops**.
See the [systemd dynamic-user allocator](https://github.com/systemd/systemd/blob/v262/src/core/dynamic-user.c).

Pass the **same `StateDirectory=` name** as the original unit (the parent of
the `v3` subdirectory), and its existing `StateDirectoryMode=`. Systemd reuses
matching ownership or recursively adjusts it when the managed directory's
owner changes; if its top-level ownership already matches, it leaves children
alone. With id-mapped mounts, the host may instead show `nobody`, while the
service namespace sees the allocated uid. `StateDirectory=` provides that
mapping and writable access; guessing a numeric uid or just allowing writes
to the host path does not. State persists when the transient unit stops.
See [systemd managed directories](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html#RuntimeDirectory=).

This example assumes one `StateDirectory=<state-name>`, v3 state at
`/var/lib/<state-name>/v3`, and an unset `Group=` (or the same name as `User=`).
If the unit sets a different group, reproduce it with `-p Group=...` too.
The production config and any other uid-owned inputs must be **inside that
managed tree**, or staged by the same service-user setup on every invocation;
an external file owned by the previous dynamic uid will not be fixed by
`StateDirectory=`. Substitute the actual unchanged production config path below.
Systemd normally exposes `/var/lib/<state-name>` as a symlink into
`/var/lib/private`; this alias can remain a symlink inside the service namespace.
The checker refuses symlinked paths, so the script below resolves the existing
`$STATE_DIRECTORY/v3` there with `cd -P` and `pwd -P` before invoking it.
The preflight's `readlink -e` must also confirm that the unchanged production
config path is already canonical. See [systemd's private-directory setup](https://github.com/systemd/systemd/blob/v262/src/core/exec-invoke.c).

```sh
sh -c '
  systemctl cat "<v3-unit>" >/dev/null || exit 2
  case "$(systemctl is-active "<v3-unit>")" in
    inactive|failed) ;;
    *) echo "stop v3 first" >&2; exit 2 ;;
  esac
  systemd-run --unit=lightycon-ha-route-check --collect \
    -p DynamicUser=yes -p "User=<service-user>" \
    -p "StateDirectory=<state-name>" -p "StateDirectoryMode=<state-mode>" \
    -p LoadCredential=ha-authority:/path/to/protected/ha-authority \
    -p RuntimeDirectory=farbspiel-v3 -p RuntimeDirectoryMode=0700 \
    -p Environment=PATH=/run/current-system/sw/bin:/usr/bin:/bin \
    -p TimeoutStopSec=8min --pipe --wait /bin/sh -eu -c "$1"
' lightycon-ha-route-check '
  state_directory=$(cd -P "$STATE_DIRECTORY/v3" && pwd -P)
  install -m 0600 "$CREDENTIALS_DIRECTORY/ha-authority" "$RUNTIME_DIRECTORY/ha-authority"
  exec python3 /opt/lightycon/scripts/ha-route-check.py \
    --config /path/to/private/v3-runtime.json \
    --state-directory "$state_directory" --light reference-light --hold 3
'
```

Both outer `sh -c` wrappers keep refusal exits inside a child shell, including
when pasted into fish or an interactive shell. Each requires an existing unit in `inactive`
or `failed` state; active, transitional and unknown states stop before
`systemd-run` can change state ownership, create runtime storage or copy credentials.
The final argument supplies the service-user credential-copy script. The inner
`sh -eu` runs both the copy and the checker as the selected fixed or dynamic
user; a failed copy prevents the checker from starting.

On filesystems with ACLs, systemd may deliver a root-owned credential readable
by the service uid through an ACL. Both custody checks deliberately refuse that
inode. Both commands copy it **as the service user** into its own `0700`
runtime directory at `/run/farbspiel-v3`, producing a service-owned `0600`,
single-link `ha-authority` file at the production config's existing path. It does
not change the source's owner or permissions. Systemd removes the copied file
and runtime directory when this check's unit stops. `--pipe --wait` returns the
check's output and status; the stop timeout allows guarded restoration to finish.
See [systemd credentials and runtime directories](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html)
and [systemd-run](https://www.freedesktop.org/software/systemd/man/latest/systemd-run.html).

`--hold` defaults to 3 seconds; allowed range: greater than 0 through 10. The check
records a private snapshot, changes brightness (or turns an on/off-only light off),
confirms the look in that field with a fresh read, holds, compares again, restores
the snapshot, and confirms restoration. Devices may round brightness, including
255 to 254; the actual post-look read is the comparison baseline for each entity.
If the light is initially off, real HA reports null brightness, color mode and
effect: the check turns it on without guessing those settings, then turns it off
again. Off states compare on power alone; hidden settings are not observable.
Unrestorable on-state snapshots are refused before writing. Ctrl-C, SIGTERM and
SIGHUP still run guarded cleanup; hold sleep steps are at most 0.1 seconds.

The requested hold is only part of the changed interval. The five-second per-entity
polling gaps, controller admission and network readback add time. In the healthy
single-entity fake, a three-second hold leaves the light changed for about ten
seconds and verifies restoration about 4.5 seconds later. Each operation has a
30-second network/admission deadline. A conservative successful-cleanup budget is
**hold + 302 seconds** from the first look write to the last restore write: up to
30 seconds for the rest of the apply batch, 120 for two post-look reads (each
with one retry; the second read only if unchanged), 60 for pre-restore health
(one retry), 60 for the fresh pre-restore read (one retry), 30 for the restore
batch, and up to four 0.5-second retry backoffs. This is 305 seconds at the
default hold, or 312 at the maximum; final verification can add another 121
(two observations, each with one retry and a 0.5-second retry backoff).
Local filesystem stalls and process scheduling are outside those deadlines.
If the device stays unreachable, a write remains quarantined, or another actor
changes it, restoration is not guaranteed and the changed interval has no finite
bound. Failed post-write readbacks, pre-restore checks and restore readbacks each
get one retry after a 0.5-second backoff. Both attempts are reported, preserving the adapter's
error word with the retry marker in a separate field. Two failed post-write
readbacks leave no safe baseline: exit `1`, report the failure, and do not
restore. An unchanged post-look read or a mismatched restore read gets one more
observation, with the same bounded retry. Writes are never retried automatically.

Restore eligibility requires an accepted write, readback showing the look's own
power change or brightness movement while still on and within 3 of its target
on HA's 1–255 scale, and a fresh pre-restore read equal to that readback.
This accepts 255 read back as 254 without claiming arbitrary dimming or
brightening as ours. If both post-look observations were unchanged from the
snapshot and the fresh pre-restore controls equal the full expected look exactly,
the check restores that entity too. Every control field the look sets must match; a
power-only look sets only power. This late confirmation does not allow
brightness tolerance or discard an observed foreign change. Other unconfirmed
changes remain untouched. Entities already at their snapshots need no write;
other unchanged entities are still restored, including after a known-partial
apply. Fresh changes from a confirmed post-look baseline prevent restoration
of that entity: `changed-by-someone-else`. A changed colour alone does not confirm
a brightness look and is left untouched (exit `1`);
an off readback contradicts a brightness look and is left untouched (exit `3`).
An unconfirmed look still restores other eligible entities. When restoration is
not confirmed, the result message says the lamp may still show the look. HA
offers no atomic compare/write here; identical-value foreign writes cannot be detected.
Readback proves HA's reported state; observe physical visibility yourself.
Uncertain writes retain quarantine. Hue requires an independent fresh guard;
the standalone factory supplies none, so Hue is refused. Sky is always refused
(contract v3 §11 A8).

One JSON line reports the public light ID, kind, route, step outcomes, timings
and verdict, without tokens, endpoints, entities or HA users. Exit codes: `0`
passed/restored, `1` failed, `2` refused, `3` foreign change, `129`/`130`/`143`
SIGHUP/SIGINT/SIGTERM with restoration. A signal before the first write gives
`refused` (exit `2`) with `interrupted-before-write`. Inspect failed or unconfirmed
restoration before restarting v3.

For `ConfigurationError`, the failed step's `message` and the final result
step's `message` keep the `invalid v3 configuration` prefix and append
`stage=<stage> light=<id-or-> field=<field> check=<check>`. The labels match
startup diagnostics: code-owned stage/field/check and the failing row's validated
public light ID, including non-target lights, or `-` whenever no public light ID
has been validated yet, including the `env`, `state-dir`, `config-file` and
`config-json` stages.
For example, a missing config reports `invalid v3 configuration stage=config-file
light=- field=FARBSPIEL_V3_CONFIG_FILE check=missing`. Paths,
configuration/credential values and underlying exception text stay private.
Configuration refusal still exits `2`.

Credential-staging problems in the systemd `CREDENTIALS_DIRECTORY` fallback
also report as configuration refusals with `stage=credential`, the validated
target light ID and `field=credential_file`. Missing directories or credentials
use `check=missing`; access denials use `check=access`, unsafe file modes use
`check=mode` and symlinks use `check=symlink`. The verdict remains `refused`
with exit code `2`.

## Test

```sh
./scripts/test.sh
```

The script runs the controller, fake, adapter and library suites and checks the page's inline JavaScript and scene
module with Node. The suites can also run individually from the repository root:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p 'test_farbspiel.py'
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p 'test_lights_fake.py'
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p 'test_pairing_day.py'
```

The pairing-day rehearsal uses the production HTTP handler, v3 runtime, adapters
and private stores with injected in-process Hue, Canvas, Sky and MQTT peers.
Socket creation and DNS are forbidden throughout that suite. It commissions in
that order, reloads authority after restart, applies looks, exercises failure
and retry, then evaluates house frames and Stop with saved opt-out, per-run
exclude and listed-only controllers. Hue house frames use the fake's explicit
reviewed stream implementation; the production stream/firmware gates above
remain open. CI runs the complete gate with each reviewed dependency,
`paho-mqtt==2.1.0` and `paho-mqtt==2.2.0`, without PySocks. Install either version
to run the real-Paho queue, production-import and loopback-broker suites;
without Paho those suites report skips. Other versions and proxy-capable
installations refuse the direct pendant with one value-free
`pendant.unsupported-mqtt-library` warning per adapter start. Status follows
the contract's ordered table: `unpaired` / `not-paired` before broker authority
is validated, `unsupported` / `unsupported` if authority is already valid;
higher-priority guards still take precedence.
Missing, custody-refused or invalid pendant credentials emit one value-free
`pendant.not-paired check=missing|custody|parse` warning per failure episode.
Polling retries do not repeat it; a successful credential parse re-arms it for
later failures, even if the subsequent connection attempt fails.
Status uses the existing `unpaired` state and `connection.blocked=not-paired`;
the MQTT field remains `disconnected` until the broker validates the connection.

Hue streaming never sends CLIP Stop. Stop/end/cancel closes DTLS once and keeps
the latest default/off look pending until an authoritative read or ordered event
shows inactive; the look then uses the normal guard and a two-second fade.
After 15 seconds the look is dropped with one `hue-release-timeout` diagnostic;
Start stays refused until inactive. Own-residual activity after release/restart
is private known activity, not external syncing, and never auto-resumes.

A quarantined Hue claim or stream clears by read-only proof after every affected
dispatch is settled and has waited `max(15 seconds, RELAXATION_WINDOW)` plus the
relaxation backoff window (normally 20 seconds total). Recovery reads the complete
area and member collections in that pass, with an unchanged guard epoch, and
requires a verified `/auth/v1` application identity: the area must be inactive
or active under a different application, with no local DTLS session open or
provisioning. Missing identity, failed reads, changed binding, bad recovery or
active writes prevent clearance. Mixed light work still needs its own ordering
proof or existing relaxation. Clearance logs a value-free `cleared by proof`
diagnostic and persists the journal; it sends no Stop or other write and leaves
playback stopped. A mixed clearance using light relaxation retains that label
and its late-write monitoring.

After a restart with a rotated application key, an area still active under the
old application reads as foreign and can clear quarantine through this proof.
This accepted behaviour is safe: recovery sends no write, Start remains refused
with `syncing`, and playback stays stopped.

On pairing day, keep `reviewed_nonstealing=False`. Only after recording physical
evidence that Start on an active area preserves its owner, close_notify and
lost-session timeout lead to inactive (with measured durations), and the lights'
end state is understood, set the private service process flag
`LIGHTYCON_HUE_STREAM_COMMISSIONED=1` and restart. Default is closed; other values
do not open it. This flag is separate from the public API. The full ordering
procedure is in [the adapter interface](docs/adapter-interface.md).

### Attended Hue stream commissioning

Run `scripts/hue-stream-commissioning-check.py` as the stopped service's user,
with its existing private v3 config, `STATE_DIRECTORY` (or `--state-directory`),
paired Hue authority and reviewed area binding. Use an owned 0700 state directory
and recovery directory, and the same 0600 config and authority custody as the
runtime. The tool holds the runtime lock through cleanup; leave the service
stopped for every phase. It never pairs or imports credentials. Hue authority
comes only from the service's stored controller authority, as with
`hue-binding-readout.py`; a deployment credential or `CREDENTIALS_DIRECTORY`
entry cannot substitute for completed bridge pairing. Ensure matching OpenSSL 3
libraries are available (the overrides below also apply to this tool).

Stay with the TV and lights throughout. First turn **TV sync on** using the
Sync Box controls, then run the foreign-owner check:

```sh
python3 scripts/hue-stream-commissioning-check.py \
  --config /absolute/private/config.json --light hue-area \
  --state-directory /absolute/private/state \
  --phase foreign-active --operator-confirmed-sync-on
```

Substitute the configured public Hue light ID for `hue-area`. The confirmation
flag records the person's action; the tool also requires an authoritative
foreign-active observation. It sends exactly one active-area Start, opens no
DTLS connection and sends no frames, then observes the original owner for up to
three seconds, polling at most one second apart. `owner-preserved` and `refused`
(a rejected Start with the original owner preserved) pass this phase. A final
read after that window has its own half-second bound. Failed reads are retried
within the window; `readable_samples` and `observation_read_errors` count the
evidence. `owner_preserved` is null if no sample was readable, true when every
readable sample retained the original owner, and false only on a readable
ownership change or malformed ownership/binding state, including empty or
malformed channels in a successful read. Such anomalies remain
failures even if the original state returns; only transport exceptions count
as read errors. `owner-not-preserved` requires that positive evidence.
`foreign-preserved-start-unclassified` means the owner stayed active but the
production classifier could not recognize a received Start reply.
`foreign-preserved-start-no-reply` means the owner stayed active but no Start
reply arrived. `start-unconfirmed` means Start or ownership could not be
confirmed. `foreign-preserved-start-invalid-reply` means a reply arrived but
failed production validation (for example, an out-of-range status or oversize body).
These fail with non-zero exit
status and keep commissioning blocked. `stolen`
fails the phase and immediately uses the adapter's local-only release, then
polls read-only for up to 30 seconds; `stolen_to_inactive_seconds` records a
confirmed release, or its step reports timeout. The tool never sends CLIP Stop,
including after a steal. The Sync Box stops syncing in the stolen case and must
be restarted by hand. Note privately whether its TV output visibly paused
during the foreign-active check, even when the original owner was preserved.
There is no Stop override flag.

Every Start in every phase appends an object to `evidence.start_reply`, in send
order. It contains `http_status` when an integer status is known, even when
production validation rejects that reply, a recursive
`body_key_tree` of JSON keys and value types (arrays show only type and length), masked
`error_descriptions`, and `data` entries containing only an allowlisted protocol
`rtype` and the boolean `rid_matches_area`. `budget_seconds` records the original
Start scope timeout without changing it; the foreign probe retains its one-second
scope. `elapsed_seconds` measures the Start call; `outcome` records `accepted`,
`rejected`, `unclassified-reply`, `invalid-reply`, `no-reply` or
`unconfirmed`, and `exception` retains only the exception class name on failure
(also when no reply was returned). `invalid_reply` is present, and true, only
for a returned value that failed production validation. These are value-free
diagnostics: resource
and application IDs, authority values, raw bodies and other body values are
omitted. Keys survive only if they match `^[a-z_][a-z0-9_]{0,23}$`, contain no
known authority value, no hex run of six or more characters, no run of four or
more digits, and no uninterrupted run of 12 or more letters/digits (an underscore
breaks that run); other keys become `<x>`. Descriptions mask UUID-like
strings, hex runs of six or more characters, IPv4 and IPv6 addresses, MACs with
colon or hyphen separators, emails, dotted hostnames, tokens of 12 or more
letters/digits/hyphens/underscores, runs of four or more digits, and known
authority values as `<x>`. Address, hostname, email and identifier masking
classifies whole whitespace tokens in linear passes. Quoted substrings (including
unmatched opening quotes) cover straight and curly quotes, parentheses, square
brackets, guillemets and backticks. The whole remainder after `of`, `for`, `named`,
`by`, `von` or `from` is masked. A possessive such as `Somebody's iPhone` masks
the whole description; other plain words may remain.
Descriptions are limited to eight entries of 160 characters, and `data` to eight
entries; descriptions longer than 4,096 input characters become `<x>` to bound
masking work. Trees stop at depth six and 64 nodes. `truncated` reports omissions at
these limits or the serialized-size cap; each reply's evidence stays below 4 KiB.
Unknown rtypes and rtypes containing the same hex/digit runs are masked too.
`invalid-reply` means the transport returned a value that failed production
validation; `no-reply` means no value returned. Non-JSON wire bodies appear as a
null type because the production transport already discards their contents.
Capture uses the existing production request lane and never broadens its Start
classifier. A capture failure is marked `capture_failed`; it cannot replace the
production result or exception.

Next turn **TV sync off**, confirm the area has become inactive, and set every
member to a plain static look first (preferably all members on in one colour).
Gradient points, active effects (including timed effects), active signaling and dynamic/scene status refuse before any
write with `snapshot-not-restorable`. Then run:

```sh
python3 scripts/hue-stream-commissioning-check.py \
  --config /absolute/private/config.json --light hue-area \
  --state-directory /absolute/private/state --phase own-release
```

This phase snapshots member on/brightness/native-colour controls privately,
starts a neutral 5% stream at no more than 20 Hz for at most three seconds,
closes with `close_notify`, and waits up to 30 seconds for authoritative inactive.
It then starts another approximately one-second stream and disposes that local
session without `close_notify` to measure the lost-session timeout. Setup uses
the adapter's ordinary bounded receipts. It records both measured durations,
end-state counts and per-member changed booleans. Each attempt also reads a
`pre-start-baseline` after the tool's power-on preparation. The end-state step
compares against both that baseline and the original snapshot, distinguishing
`reverts-to-pre-stream`, a native readback matching the neutral 5% last frame
(`keeps-last-frame`), and other changes. Record the visible behavior too; native
readback cannot prove what streamed pixels looked like. All members on before
the run gives the clearest baseline.

If Start raises `ambiguous-command`, the tool records `start-unclassified` when
a valid reply was received but not classified, `start-invalid-reply` when a
received reply failed production validation, or `start-no-reply` when none arrived. It
observes read-only until inactive (up to 30 seconds), and reports
`cleanup_to_inactive_seconds` plus `own_active_observed`. That boolean compares
the active streamer against the existing `/auth/v1` application identity; no
identity is printed. The tool then attempts the usual restoration. It does not
retry Start or continue streaming after any of these outcomes, and the result
remains failed even if cleanup succeeds.

It restores changed members' saved controls through the normal guarded look
lane, with a fresh bounded operation per member command and a two-second fade,
then confirms by static readback. Non-static state acquired during streaming
does not block these repair writes; a still non-static final readback fails
with `restore-failed`. Members already matching the static snapshot are skipped;
an end state of `restored` needs no restore writes. Originally-off members have
their saved brightness/colour restored while on, then fade back off. A foreign streamer, unknown ownership,
release timeout or an unconfirmed restore fails the check; it never forces a
look over an active area. Ambiguous/unrestorable snapshots refuse before Start.

For the private binding review, run **before sealing**, on the paired
bridge-only row with **no `options.binding`**. Keep **TV sync off** and the area inactive.
Prepare the same plain static look, then use the private candidate from
`hue-binding-readout.py`:

For an operator-paced review, run one whole lamp at a time. Start with `K=1`:

```sh
python3 scripts/hue-stream-commissioning-check.py \
  --config /absolute/private/config.json --light hue-area \
  --state-directory /absolute/private/state --phase identify-item --item 1 \
  --candidate /absolute/private/review/binding-candidates.json --hold 120
```

Only candidate element `K` comes on at neutral 10%; all other members are off.
The attending agent asks “which is lit?” and the person answers privately.
End the hold with SIGINT (Ctrl-C) or SIGTERM, or let it expire; both signals
are normal hold ends. Wait for a passed result and confirmed restoration,
record the answer, then request the next item by repeating the exact command
with `--item 2`, through `--item E` (the number of candidate elements). Do not
run these commands as an unattended loop. Each run reports only that element's
ordinal, restores the original static look, and releases its stopped-runtime lock.

Then show the strip's first channel once and ask which end is lit:

```sh
python3 scripts/hue-stream-commissioning-check.py \
  --config /absolute/private/config.json --light hue-area \
  --state-directory /absolute/private/state --phase identify-strip \
  --candidate /absolute/private/review/binding-candidates.json --hold 120
```

This uses Pass B below with only the first entry of candidate `strip_order`
at neutral 10% and all other channels black. Its identification step is
`first-channel shown`, without a channel ID or ordinal. It closes the stream,
waits for inactivity, then restores as found. Both interactive phases use the
same custody, live candidate verification, guarded commands and tool recovery
as `identify`. `--item` accepts an integer from 1 through `E`; `--hold` defaults
to 120 seconds and accepts 1 through 600 seconds. With a systemd oneshot,
`--hold` bounds each display run even without an interactive terminal; allow
additional time for guarded setup, stream release and restoration in the unit's
timeout. A successful signal-ended hold exits 0; a restore failure still fails.

The existing auto-advance review remains available:

```sh
python3 scripts/hue-stream-commissioning-check.py \
  --config /absolute/private/config.json --light hue-area \
  --state-directory /absolute/private/state --phase identify \
  --candidate /absolute/private/review/binding-candidates.json --seconds 4
```

The candidate must be a service-owned 0600 regular file, with one link, in an
owned 0700 directory and no symlinks. For a bridge-only row, provide exactly one
binding in its `bindings` list (select the intended area privately if readout
returned several). Before any light write or Start, the tool checks the live
area, channel IDs, services and every service/light/device ownership chain. It
refuses any light already present in another configured bound row. At most 20
channels are allowed. The validated candidate is the temporary session binding;
its provisional `other`/`outer` roles and channel order need no TV-path approval.
An already configured binding still requires matching area, channel count and
physical membership. Other commissioning phases still require a configured
binding. Identify on an already bound row refuses with `row-recovery-pending`
if any record in its configured recovery directory covers a target light and
has pending or quarantined work, outstanding monitors or backoff, including
records from an earlier grouping. Unreadable records or torn replacements also
refuse. This inspection takes no journal locks and writes no row recovery
state. Resolve the row's recovery before identifying it.
The candidate is read without changing or sealing it, and its labels
and IDs never enter the JSON result.

Identify journals only under the service-owned 0700
`<state>/tools/hue-identify/` directory. It never writes the row's
`lights/<id>/binding.json`, row state or configured recovery directory. A clean
end removes only this run's record and lock files, preserving another area's
evidence; the tool directory is removed only when empty. A failed run retains
its evidence for private inspection. After checking the area by hand and
resolving the failure, rerun the **original candidate** until it passes and
clears its evidence, then run the new candidate. Retrying with a changed
candidate while its retained evidence cannot be recovered refuses with
`identify-evidence-pending`. A configured recovery directory overlapping this
tool namespace refuses. Never blindly delete pending work to bypass recovery
guards.

If the original candidate cannot be regenerated (for example, the area changed
in the Hue app), use a reviewed operator recovery instead of repeated retries:

1. Stop the service and ensure no commissioning tool is running. Privately
   inspect the retained tool record, check the affected lights and area by hand,
   and resolve the failed operation with TV sync off and the area inactive.
2. Have the recovery reviewed before moving evidence. Record the affected
   tool-owned record and associated lock files, the reason the original
   candidate is unavailable, the observed state, the approved archive destination
   and an exact rollback path back to their original locations. Scope this to
   the affected tool evidence; preserve any other area's records.
3. Archive those files intact outside the entire `<state>/tools/` tree, in a
   private service-owned 0700 directory with 0600 regular files. Verify the
   archived bytes and permissions before retrying; retain the archive and
   rollback record. Never delete or overwrite pending work. If rollback is
   needed, stop the service and tool again and review any new retry evidence
   before restoring the archive; never overwrite newer evidence blindly.
4. Generate and privately review a fresh candidate, then rerun the attended
   identify procedure with the service still stopped. Inspect any new refusal
   or failure before another retry.

This path applies only to evidence under `<state>/tools/hue-identify/`. Never
move, clear or edit the row's configured recovery directory, row state or
`lights/<id>/binding.json` as part of this procedure. A `row-recovery-pending`
refusal requires the row's normal recovery process.

Stay with the lights and privately map the emitted ordinals to physical
positions. Pass A follows candidate element order: all other member lights go
off before the selected whole light comes on in neutral colour at 10%.
Each item stays lit for `--seconds` (default 4, greater than 0 and at most 10).
Native member-state comparisons require exact on/off, brightness within one
percentage point, xy within Euclidean distance 0.01, and colour temperature
within two mirek. Identify compares neutral readback against its requested xy;
restoration compares against the original snapshot, allowing bridge quantisation
and small gamut corrections. A readback mismatch records `readback mismatch`
before failure; command rejection records `command rejected`.
Fresh guards precede each command, and inactivity is checked throughout each
hold and before the next item. Pass B uses one local streaming session and the
existing claim/DTLS codec: each channel in candidate `strip_order` is neutral
10% in turn, with every other channel black, at no more than 20 Hz. The tool
prepares all members on before streaming; an authoritative ownership read and
the ordinary stream owner guard precede every frame. Neither pass depends on
the production TV layout planner. It closes with `close_notify`, waits at most 30 seconds
for inactive, then restores as found and confirms by readback. An interrupt or
foreign takeover stops the pass and attempts guarded restoration; an active
foreign owner blocks restore writes. Never continue the binding review after a
failed or unconfirmed restore until the area has been checked by hand.

The item steps use only `element`/`channel`, an `ordinal`, outcome and elapsed
`seconds`. Ordinals start at one separately in each pass; channel ordinals
follow `strip_order`, not wire channel IDs. Keep this physical mapping and the
candidate private. Identify supports the binding review; the two stream
commissioning phases still need their own evidence.

Each invocation emits one value-free JSON line with `steps`, `timings`,
`evidence` and `verdict`; exit codes are 0 passed, 1 failed, 2 refused, or
128 plus the signal on interruption after cleanup (except the normal SIGINT/
SIGTERM hold ends in the interactive phases described above). Keep both phase results and
record the physical bridge/firmware version and observed member-light behavior
in private commissioning evidence. Use separate attended invocations for the
TV-sync transition. `--phase all` refuses before I/O with
`phase-all-needs-operator-transition`. Other interruptions record `interrupted`;
failed restoration remains visible in the restore step while preserving the
128-plus-signal exit code. A cleanup failure adds `cleanup-failed` without
replacing the original failure word.

Successful physical evidence from **both phases**, including the release
durations, understood end state and confirmed restoration, is required before
setting `LIGHTYCON_HUE_STREAM_COMMISSIONED=1` for the service and restarting it.
The checker opens only its local experiment instance; it never sets that flag
or changes production runtime policy. Fake bridges and loopback DTLS tests do
not commission a physical bridge or firmware.

The codec needs matching OpenSSL 3 libraries. Optional `LIGHTYCON_LIBSSL` and
`LIGHTYCON_LIBCRYPTO` overrides must be absolute library paths; symlinks are
resolved and macOS `/usr/lib/` stubs are refused. Success and failure are cached
for the process. With the commissioning flag set, construction probes the
codec; unavailable libraries leave stream support and spatial capabilities
disabled. Bindings above 20 channels also refuse streaming before any claim.
The DTLS loopback tests use `openssl s_server` from `PATH`;
without usable libraries they skip with a reason. No real devices are used.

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
The same checker extracts the page's single inline script with
`--page service/farbspiel-page.html`; the local gate pipes it to `node --check`.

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

The German lightycon page labels the start button “Abspielen”, idle playback
“Keine Wiedergabe”, the play mode “Wiedergabe”, moving scenes
“Farbwechsel”, still scenes “Feste Farben” and the default end look
“Lieblingsfarben”. It includes an own-scene editor, built-in edit/reset/hide/restore,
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

The staged direct SKY adapter uses HTTPS with a private certificate pin and
owner-provisioned key, plus LMSP pixel frames at at most 10 fps. It uses the
pixel canvas only; stream `canvas.triangle` and `features`
metadata are ignored. Device stream `standby` is assumed to mean idle and is
normalised to internal `stopped`; `receiving` is unchanged and unknown statuses
are refused. This does not change lightycon's API status words. Its `on_off`
capability means verified **minimum brightness**, not screen power-off: stop our
stream, set manual minimum, then read back. Reported brightness is validated
against `brightness_range` when present, allowing off/dimmed values such as 0
below the writable minimum. `brightness_limit` remains the output bounds; when
only one of these bounds is reported, it serves both purposes. Display `on` and
`type` metadata are tolerated and ignored. Start restores the saved brightness
mode and value only if observations still show our minimum; an owner change
cancels restoration. Physical pixel order and approximate-off behavior require
commissioning evidence before activation. Native effects remain unsupported.
Observations share the off/restore/start operation guard and remain due when
skipped. A foreign change ends only active owned output; a brightness or mode
change stops our stream without restoring the display or quarantining a known
result. Auto-mode readback verifies the recorded mode rather than an exact
brightness value, which firmware may adjust for ambient light. Commissioning
must verify this readback behavior and the manual minimum on installed firmware.

Playback lifetime is separate from the owned stream session: Start (including
preparation before the first frame) begins a run; Stop/default/off ends it. A
default-look stream does not begin a new run, so a later owner change preserves
the recorded user end. Controller notifications (`cancel`, `end_foreign`,
warnings and recovery logs) run in order after the operation guard is released;
they may synchronously call controls on the same thread. The `is_current`
predicate remains a synchronous, nonblocking check of controller intent.
Notifications raised outside an operation may arrive on an internal request
thread that still holds the HTTP permit, or during recovery. Control re-entry
in those paths fails fast through the current safety guards.

Stop invalidates the local generation and drops the frame before any wait. It
interrupts an active scheduler read (at most 0.75 s waiting for abort completion)
and reserves the next operation ahead of polls and ordinary waiting writers.
Recovery observations are interruptible too; readbacks inside our own sequences
finish without a Stop abort. Superseded sequences cannot send their next step,
and the Stop's look then runs. Cancelled or failed readbacks retain the display
cache; only a malformed or mismatching observation disables approximate off.
Abort and operation acquisition share a 2.75 s wait allowance; a cancelled read
stays due and cannot begin a second GET ahead of Stop. Physical requests still
obey the shared one-per-second budget, Retry-After/backoff, freshness, ownership
and quarantine guards. Each physical HTTP component retains its three-second
cap; a multi-step off/default look runs in the background and has no three-second
total completion promise. Stop cannot preempt an uncertain write's drain or
claim success for an unreachable device.

SKY recovery stores stream intent/session before transmission in a private 0600
atomic journal under a 0700 directory. After restart or uncertainty, it waits
for closure and the settlement window, observes the device, stops only a stream
recorded as ours, then waits and observes again. An unknown receiving stream is
foreign and is never stopped. Recovery never resumes playback. The certificate
pin is stored separately from recovery metadata; malformed recovery bytes cause
one guarded recovery cycle before reconstruction, while unsafe file metadata
remain refused. Transient storage failures are retried during recovery.

Private SKY re-pairing after a legitimate certificate change: stop the service,
verify the configured device's identity privately, construct the adapter once
with `reset_pin=True`, run the authenticated health validation, then remove the
flag before subsequent starts. This resets only certificate trust and preserves
stream ownership and uncertain-write recovery. A durable one-shot latch prevents
a retained `True` flag from resetting the replacement pin on each restart;
constructing with `False` rearms a later deliberate private reset. TCP connect
uses the remaining request budget, without the uncertain-write drain allowance.
HTTP request writes are nonblocking under the abort mutex and recheck the
permit before every partial-write retry; readiness waits leave abort unblocked.
Once requested, abort keeps TCP reset closure even if a pending read returns EOF.
No public pairing endpoint or reader control resets trust. The staged adapter
is not wired into the v2 service;
its controller interface migration remains a separate integration gate.

The standalone v3 WLED adapter accepts only explicit controller membership and
the closed runtime `/json/state` write surface. Its 1D pixel codec is pinned to
WLED 0.15.3; other firmware and 2D transforms require reviewed `WireEvidence`.
It never writes presets, configuration, geometry, playlists or realtime override.
The socket-free fake proves protocol behavior, not hardware commissioning.

Every interface-v2 mutation returns `DispatchResult`: not-sent, accepted,
definitely-rejected, known-partial or uncertain, with the fixed error word,
cancellation, current quarantine epoch and ordered component accounting.
Frames and pairing replies are unwrapped from successful results.
`snapshot()` returns detached observation, generation, quarantine scope,
reconciliation evidence and bounded dispatch/late-reply accounting; the legacy
`dispatch_status()` record remains a private recovery diagnostic. An uncertain
write quarantines its bound outputs. Schedule health/current refreshes and
explicit `reconcile(epoch=..., context=...)` independently, even while stopped
or offline. Ordinary refreshes and Stop acknowledgements never clear quarantine. Production
direct HTTP uses `WledHttpBinding` with a `RecoveryJournal` injected into the
adapter. The private journal directory must already be owned by the service
user with mode 0700, use a resolved absolute path, and contain no symlink.
First commissioning explicitly uses `create=True`; subsequent starts must use
the existing journal. A missing, corrupt, mismatched or untrusted journal
refuses construction. The lock prevents concurrent journal owners. Each
dispatch is marked with file-fsync/replace/directory-fsync **before** transmission;
unretired dispatches quarantine on startup, including crashes before timeout
classification. Every accepted dispatch, including a spatial frame, retires
immediately with a second durable save before success. Recorded acceptance is
never restored as uncertain or used as a late-write signature. A crash between
the device reply and the retirement commit still conservatively quarantines the
unresolved mark; recovery leaves playback stopped. If retirement storage fails,
the accepted look stays accepted and a bounded diagnostic records the storage
issue; the next durable mark retries storage. If retirement exhausts the receipt
deadline, the result retains `accepted` with `deadline-exceeded`, cancellation
and no frame; playback stays stopped. A failed or slow **pre-send**
commit is `not-sent` / `deadline-exceeded`, creates no command ambiguity and leaves
a retryable storage-dirty flag. Every later send still requires a successful
durable mark, which clears that flag. A potentially late storage worker is
serialized before its replacement; it cannot authorize a late transmission.
The main journal path alone is committed. A safe owned regular `.next` file is
uncommitted scratch: startup ignores its contents, and the next save overwrites
them under the journal flock before fsync/replace/directory-fsync. This also
recovers from a crash before replace without operator deletion. Symlinks,
unsafe modes, extra links or foreign ownership are refused and left untouched;
a missing or invalid main record still fails closed. Disk work holds no snapshot
lock, is serialized and deadline bounded.
Private configuration supplies a stable transport `binding_id`, changed on
retargeting; concrete HTTP also pins a digest of the numeric peer and port.
Another light's, peer's or binding's recovery state is refused. Legacy
socket-free injected callables and `quarantine` reinjection remain test seams;
they do not enable automatic relaxation or supply production crash safety.

Direct HTTP uses numeric configured addresses (loopback by default), with no
proxy, retries, redirects, file wrappers or reused connection. An unresolved
write keeps its socket and the controller lane until a complete late reply
or D=30 seconds after the caller deadline. `SO_LINGER(1,0)` is set and read back
before connecting. After a complete, validated reply, linger is disabled under
the request mutex immediately before close, giving the peer a clean EOF.
Malformed replies, uncertain write replies, aborts, timeouts and connect/send
failures retain zero linger for a reset. Abort calls `shutdown(SHUT_RD)` under
the request mutex, then waits outside it for at most one second for the request
thread to close.
The descriptor stays valid until that close, so even a read entered after
shutdown wakes with EOF. Zero linger stays enabled for the reset without a
preceding FIN. Only a worker that has not finished within the bound requires
an abort-side fallback close, recorded as `abort_fallback_close`. A request
thread abort closes directly without waiting on itself. Closure evidence is
computed after the actual abortive close and verifies descriptor -1 and zero
linger; a graceful close never supplies abortive-close evidence.
Reads abort at their caller deadline, with no 30-second write drain. A firmware
`503 {"error":3}` read response is a skipped observation respecting Retry-After;
it changes neither the last successful observation nor the running frame.
Missing-map GET 404s are classified without content decoding, including the
firmware's gzip HTML error page. Their framing is validated and their declared
body is read completely before graceful close. A gzip 200 map remains
unsupported by this HTTP profile and never becomes a false absence or
identity-map assumption.
A late reply reclassifies
acceptance separately from cancellation, never publishes the cancelled frame,
and alone does not clear quarantine. An injected reviewed
`writes_settled(write_ids)` may still provide a device-side ordering proof.
Otherwise contract A7 enables the **availability relaxation**, which is not an
ordering proof: after verified closure, wait S=3 seconds, conservatively also
retain the original D window after an early late reply, then begin the complete
evidence observation. A validated late application acceptance or refusal also
allows that evidence sequence after D and S, despite its graceful close.
An in-process adapter rebuild preserves a shared transport's live request and
waits S after its actual close. Under the reviewed process-restart rule, startup
counts as the old process's verified abortive close (its sockets already had
zero linger). An unresolved mark then waits a fresh S=3 seconds and requires the
complete evidence observation; restarting alone never clears it. Before first
contact, a quarantined light reports `ambiguous-command` with its guard still
unknown. Persisted monotonic timestamps and device uptime are never used as
barriers.

| Uncertain command | Required observation and identity | Unobservable / clearance |
| --- | --- | --- |
| Runtime power/brightness, colour/effect/freeze, individual pixels | Validated `/json/si`, active map read (or confirmed absent), and confirming `/json/si`: master and affected segment power/brightness, effect/freeze/colour, realtime `live`, playlist, UDP isolation, exact segment/map identity and firmware. External ownership prevents clearance. | State reads never report individual-colour `i` values. No exact pixel receipt is inferred. Atomic matching-epoch retirement records `proof` or `cleared by relaxation`; both leave playback stopped. |

For 10 minutes after relaxation, a qualifying observable match to a cleared
uncertain command that contradicts current intent records a suspected late
write only on a new observed transition. The command can raise one suspicion;
the triggering observation becomes the new baseline. A running output ends
with reason `foreign` and no look, and a new quarantine epoch starts. A9 never
disables recovery: its window starts at the suspicion and is
`max(S, min(2^k * S, 600 seconds))`, with k incremented per suspicion and reset
after 24 hours without one. The private journal persists k, the last suspicion,
epoch, transition baselines and at most 32 incident/monitor entries. On restart
the ages and any active suspicion window start conservatively from a fresh
monotonic origin; wall clock changes cannot shorten them. A newer suspicion
supersedes the window and prevents an older clearance from retiring its epoch.
Clearance still requires fresh evidence, leaves playback stopped and admits
an explicit new Start. The detector does not attribute the change's origin.
Pixel-only changes are unobservable and cannot
trigger this detector; neither can changes overwritten before observation.
Monitoring survives restart with a fresh conservative 10-minute interval.
Off refuses during quarantine; explicit epoch reconciliation must complete first.
Unknown static freezes are foreign looks: off and fresh spatial output are
allowed; colour/effect looks requiring an unowned release are `unsupported`.

Steady spatial output sends only segment `id` and `i`. Power and master/segment
brightness are asserted on the initial intent; an explicitly changed brightness
setting adds only master brightness after a fresh power observation, because a
nonzero root `bri` implicitly powers on WLED. Off looks preserve master and
segment brightness. Health retains the independently observed
effect identity and checks power/brightness/freeze, realtime ownership and
membership every 10 seconds. A trustworthy divergence cancels without a look.
Adapter-originated ends (including failed health and partial/late dispatches)
latch: further frames return `deadline-exceeded` until the controller calls `cancel()` to fence
the old generation and start a new run. Recovery and later healthy observations
never reset this latch. Invalid layouts refuse spatial Start as `400 unsupported`.
The acknowledgement contains only `success`, so it does not refresh health or
observe pixels, realtime status, or a freeze overwritten by the pixel write.
At the one-second floor this costs 1 request/s, shared state/info health costs 0.1/s,
and map plus identity confirmation and effect-list refresh cost 3/300/s:
1.11 requests/s within the 2/s aggregate limit. Explicit brightness changes need
an additional power read and share the same 2/s budget. All requests retain 0.5-second
spacing; bulk writes retain one-second spacing. Power-up alone may need one
extra preparation POST. Missed frames are not queued. The caller schedules
health/current every 10 seconds and layout/list every 300 seconds; due health
is also checked before frames; a skipped observation stays due for the next
eligible tick and never renews freshness or poisons caches. Frames fail fast on
lane contention; looks wait within the original deadline, after Stop cancels
local work. New looks fence obsolete waiters. Spacing waits, permit waits and
the configured response allowance are included in the three-second deadline.
All I/O mutations accept the original `DispatchContext` with the controller's
complete-request receipt deadline and generation/ownership fence. Queuing never
restarts that deadline; a missing, expired or superseded context safely refuses
`deadline-exceeded`. Local cancel, frame clear, effect-list validity and connection
precheck/commit perform no I/O. Frame publication can only remap the program of
the current complete accepted receipt, with unchanged samples and a recomputed
canonical public-time hash. This direct-only binding refuses HA selection or
fallback without an HA binding; saving the same direct preferences preserves caches.

Spatial preflight measures ArduinoJson-6 document memory independently from
encoded JSON bytes: ESP32-S2 24576, other reviewed ESP32 architectures (including
S3/C3) 32767, ESP8266 10240, and HTTP bodies strictly below 16384 bytes. The table
is pinned to the reviewed WLED 0.15.3 `const.h`/ArduinoJson-6 build profile;
alternate firmware requires an explicit reviewed compatible `build_firmware`
pin, independently of pixel mapping evidence. Unknown required capacities
project unsupported, with no writable capabilities. It budgets 16-byte variant
slots and conservatively counts all strings without deduplication. The independent fake models WLED's zero-copy
parser. Oversized complete frames/layouts are refused, never truncated or split
into a misleading complete receipt. Real chip/count limits and firmware-specific
gamma/2D mapping still need commissioning evidence.

For native effects, the 0.15.3 `FX.h`/`FX.cpp` 2D-only mode IDs are excluded
whenever any bound segment is 1D; labels never establish compatibility. A
different firmware/build without a reviewed 1D effect profile exposes only Solid
on a strip. This is separate from the parser-capacity and pixel-mapping pins.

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
